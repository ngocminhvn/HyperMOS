#!/usr/bin/env python3
"""Kaorios Android 12-17 Auto-Patcher (v2.0.6.4, fail-closed).

Canonical cross-version entry point for Android 12, 13, 14, 15, 16 and 17 smali.
Hook patching is selected by verified class/method layout rather than by blindly
assuming that every OEM ROM of the same Android generation is identical.

Supported targets:
- ActivityThread.smali (process initialization hook)
- ComputerEngine.smali (Hidden App / package states / installer / FakeGApps hooks)
- SystemServer.smali (initSystemServer lifecycle hook)
- AppsFilterBase.smali (UID package visibility hook)
- AccessibilityManagerService.smali (accessibility state & list hiding hooks)
- AndroidKeyStoreKeyPairGeneratorSpi.smali & AndroidKeyStoreSpi.smali (software keypair & chain hooks)
- KeyStoreSecurityLevel.smali & KeyStore2.smali (Keystore2 security-level & virtual key hooks)
- ContentProvider$Transport.smali (settings call & query spoof hooks)
- Instrumentation.smali (context initialization hook)
- ApplicationPackageManager.smali (hasSystemFeature & installer provenance hooks)
- Settings$NameValueCache.smali (developer/ADB-status entry guard)
- Build.smali & Build$VERSION.smali (optional Android 17-only Build spoof)
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import importlib.util
import re
import sys
import tempfile
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent

_STRING_OR_COMMENT_RE = re.compile(r'"(?:\\.|[^"\\])*"|#[^\r\n]*')
_END_METHOD_RE = re.compile(r'(?m)^[ \t]*\.end method[ \t\r]*(?:\r?\n|$)')


def _unique_label(base: str, method_body: str) -> str:
    """Return base if not already a label in method_body, else base + _<hex4>."""
    candidate = base
    suffix = hashlib.sha256(method_body.encode()).hexdigest()[:4]
    while re.search(rf'(?m)^\s*{re.escape(candidate)}\s*$', method_body):
        candidate = f"{base}_{suffix}"
        suffix = hashlib.sha256((method_body + suffix).encode()).hexdigest()[:4]
    return candidate


def slow_print(text: str, delay: float = 0.01) -> None:
    for line in text.splitlines():
        print(line)
        time.sleep(delay)


def _load_sibling(filename: str, module_name: str):
    target = SCRIPT_DIR / filename
    if target.is_file():
        spec = importlib.util.spec_from_file_location(module_name, target)
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    return None


mod_at = _load_sibling("patch-activitythread-a17.py", "at_patcher")
mod_ce = _load_sibling("patch-services-a17.py", "ce_patcher")
mod_ss = _load_sibling("patch-systemserver-a17.py", "ss_patcher")
mod_af = _load_sibling("patch-appsfilter-a17.py", "af_patcher")
mod_a11y = _load_sibling("patch-accessibility-a17.py", "a11y_patcher")

mod_v_fw = _load_sibling("verify-framework-a17-hooks.py", "v_fw")
mod_v_ce = _load_sibling("verify-services-a17-hooks.py", "v_ce")
mod_v_ss = _load_sibling("verify-systemserver-a17-hooks.py", "v_ss")


class PatchStatus:
    PATCHED = "PATCHED"
    ALREADY_PATCHED = "ALREADY_PATCHED"
    UPDATED = "UPDATED"
    UNSUPPORTED_LAYOUT = "UNSUPPORTED_LAYOUT"
    FAILED = "FAILED"
    NOT_TARGET = "NOT_TARGET"


# ==========================================
# SHARED SMALI HELPERS (SmaliOps port)
# ==========================================

def _find_comment_start(line: str) -> int:
    in_string = False
    escaped = False
    for idx, ch in enumerate(line):
        if in_string:
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == '#':
                return idx
    return -1


def _split_code_and_comment(line: str) -> tuple[str, str]:
    pos = _find_comment_start(line)
    return (line, "") if pos < 0 else (line[:pos], line[pos:])


def _strip_data(line: str) -> str:
    return _STRING_OR_COMMENT_RE.sub("", line)


def _replace_in_code(text: str, transform) -> str:
    parts = re.split(r'("(?:\\.|[^"\\])*"|#[^\r\n]*)', text)
    for idx in range(0, len(parts), 2):
        parts[idx] = transform(parts[idx])
    return "".join(parts)


def _has_range_crossing_boundary(method_body: str, locals_count: int) -> bool:
    range_re = re.compile(r'\{\s*([vp])(\d+)\s*\.\.\s*([vp])(\d+)\s*\}')
    for line in method_body.splitlines():
        inst = _strip_data(line)
        if '/range' not in inst:
            continue
        for k1, n1, k2, n2 in range_re.findall(inst):
            start_phys = (locals_count if k1 == 'p' else 0) + int(n1)
            end_phys = (locals_count if k2 == 'p' else 0) + int(n2)
            if start_phys < locals_count and end_phys >= locals_count:
                return True
    return False


def _find_method_span_by_sig(content: str, method_sig: str) -> tuple[int, int, str] | None:
    anchor = re.search(rf'(?m)^(\.method[^\r\n]*?\s+{re.escape(method_sig)}[ \t\r]*)$', content)
    if anchor is None:
        return None
    end_match = _END_METHOD_RE.search(content, anchor.end())
    if end_match is None:
        raise ValueError(f"unterminated method: {method_sig}")
    end_token_at = content.index(".end method", end_match.start())
    return anchor.start(), end_token_at + len(".end method"), content[anchor.start():end_token_at]


def _scratch_entry_offset(method_body: str, directive_end: int) -> int:
    offset = directive_end
    annotation_depth = 0
    for line in method_body[directive_end:].splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith(('.annotation ', '.subannotation ')):
            annotation_depth += 1
        elif stripped.startswith(('.end annotation', '.end subannotation')):
            annotation_depth -= 1
        elif annotation_depth == 0 and stripped and not stripped.startswith((
            '#', '.param ', '.end param', '.line ', '.local ', '.end local',
            '.restart local', '.prologue', '.epilogue'
        )):
            if stripped.startswith('.'):
                raise ValueError(f'unsupported method metadata: {stripped}')
            return offset
        offset += len(line)
    raise ValueError('method stock instructions not found')


def _parse_method_param_types(method_header: str) -> tuple[list[str], int | None]:
    sig_prefix = method_header.split('(', 1)[0]
    params_desc = method_header.split('(', 1)[1].split(')', 1)[0] if '(' in method_header else ''
    modifiers = set(sig_prefix.split())
    types: list[str] = [] if 'static' in modifiers else ['obj']
    first_int_slot: int | None = None
    i = 0
    while i < len(params_desc):
        ch = params_desc[i]
        if ch in ('J', 'D'):
            types.extend(('wide', 'wide_hi'))
            i += 1
        elif ch == 'L':
            end = params_desc.find(';', i)
            if end == -1:
                raise ValueError(f"malformed descriptor in method header: {method_header}")
            types.append('obj')
            i = end + 1
        elif ch == '[':
            i += 1
            while i < len(params_desc) and params_desc[i] == '[':
                i += 1
            if i < len(params_desc) and params_desc[i] == 'L':
                end = params_desc.find(';', i)
                if end == -1:
                    raise ValueError(f"malformed array descriptor in method header: {method_header}")
                i = end + 1
            elif i < len(params_desc):
                i += 1
            types.append('obj')
        else:
            if ch == 'I' and first_int_slot is None:
                first_int_slot = len(types)
            types.append('int')
            i += 1
    return types, first_int_slot


def _normalize_with_preserved(
    body: str,
    param_types: list[str],
    extra_locals: int,
    preserve_slots: list[int] | None = None,
) -> tuple[str, int, int, int, dict[int, int]]:
    preserve_slots = list(preserve_slots or [])
    width = len(param_types)
    directive_re = re.compile(r'(?m)^(?P<indent>[ \t]*)\.(locals|registers)[ \t]+(?P<num>\d+)(?P<tail>[ \t]*(?:\r?\n|$))')
    directive = directive_re.search(body)
    if directive is None:
        raise ValueError("unsupported method: missing .locals/.registers directive")
    count = int(directive.group('num'))
    is_locals = directive.group(2) == 'locals'
    base = count if is_locals else count - width
    scratch = base + width
    save_base = scratch + extra_locals
    if len(preserve_slots) != len(set(preserve_slots)):
        raise ValueError("unsupported method: duplicate preserve slot")
    preserve_offsets: dict[int, int] = {}
    preserve_width = 0
    for slot in preserve_slots:
        if not 0 <= slot < len(param_types):
            raise ValueError(f"unsupported method: preserve slot {slot} out of bounds")
        ptype = param_types[slot]
        if ptype == 'wide_hi':
            raise ValueError(f"unsupported method: preserve slot {slot} points to high half of wide parameter")
        preserve_offsets[slot] = preserve_width
        preserve_width += 2 if ptype == 'wide' else 1
    total_locals = save_base + preserve_width
    if base < 0 or total_locals > 255:
        raise ValueError("unsupported method: register limit exceeded")
    if extra_locals > 0 and base < 2 and total_locals + 2 > 255:
        raise ValueError("unsupported method: register limit exceeded")

    nl = "\r\n" if "\r\n" in body else "\n"
    trailing_nl = nl if body.endswith(("\n", "\r")) else ""
    lines = re.split(r'\r?\n', body.rstrip('\r\n'))
    for idx, line in enumerate(lines):
        trimmed = line.strip()
        if trimmed.startswith('.param ') or trimmed == '.param' or trimmed.startswith('.end param'):
            continue
        inst, suffix = _split_code_and_comment(line)
        rewritten = _replace_in_code(
            inst,
            lambda code: re.sub(r'(?<![\w/$;>:])p(\d+)(?![\w/$;])', lambda m: f"v{base + int(m.group(1))}", code),
        )
        lines[idx] = rewritten + suffix
    normalized_body = nl.join(lines) + trailing_nl
    d2 = directive_re.search(normalized_body)
    if d2 is None:
        raise ValueError("missing register directive")
    indent = d2.group('indent') or "    "
    updated_directive = f"{indent}.locals {total_locals}{nl}"
    with_directive = normalized_body[:d2.start()] + updated_directive + normalized_body[d2.end():]

    prologue_lines: list[str] = []
    for idx, ptype in enumerate(param_types):
        if ptype == 'wide_hi':
            continue
        op = "move-object/16" if ptype == 'obj' else ("move-wide/16" if ptype == 'wide' else "move/16")
        prologue_lines.append(f"    {op} v{base + idx}, p{idx}")
    saved: dict[int, int] = {}
    for slot in preserve_slots:
        ptype = param_types[slot]
        op = "move-object/16" if ptype == 'obj' else ("move-wide/16" if ptype == 'wide' else "move/16")
        reg = save_base + preserve_offsets[slot]
        saved[slot] = reg
        prologue_lines.append(f"    {op} v{reg}, p{slot}")
    entry = _scratch_entry_offset(with_directive, d2.start() + len(updated_directive))
    prologue = nl.join(prologue_lines) + nl
    result_body = with_directive[:entry] + prologue + with_directive[entry:]
    return result_body, base, scratch, entry + len(prologue), saved


def _normalize_for_scratch(
    body: str,
    param_types: list[str],
    extra_locals: int,
) -> tuple[str, int, int, int, dict[int, int]]:
    return _normalize_with_preserved(body, param_types, extra_locals, [])


def _inject_before_object_returns(body: str, build_hook) -> tuple[str, int]:
    pattern = re.compile(r'(?m)^(?P<indent>[ \t]*)return-object[ \t]+(?P<reg>[vp]\d+)[ \t]*(?:#[^\r\n]*)?[ \t\r]*$')
    matches = list(pattern.finditer(body))
    if not matches:
        raise ValueError("return-object not found for post-hook injection")
    nl = "\r\n" if "\r\n" in body else "\n"
    new_body = body
    for m in reversed(matches):
        hook = build_hook(m.group('reg'), m.group('indent'), nl)
        new_body = new_body[:m.start()] + hook + new_body[m.start():]
    return new_body, len(matches)


# ==========================================
# CÁC HÀM PATCH KAORIOS HOOK (ANDROID 12-17)
# ==========================================

def patch_activity_thread(content: str, update: bool = False) -> tuple[str, bool]:
    if mod_at is None:
        raise ValueError("patch-activitythread-a17.py required for ActivityThread patch but unavailable")
    try:
        return mod_at.patch(content, update=update)
    except TypeError:
        return mod_at.patch(content)


def patch_computer_engine(content: str, update: bool = False) -> tuple[str, bool]:
    if mod_ce is not None:
        try:
            return mod_ce.patch(content, update=update)
        except TypeError:
            return mod_ce.patch(content)
    raise ValueError("patch-services-a17.py required for ComputerEngine patch but unavailable")


def patch_system_server(content: str, update: bool = False) -> tuple[str, bool]:
    if mod_ss is None:
        raise ValueError("patch-systemserver-a17.py required for SystemServer patch but unavailable")
    try:
        patched = mod_ss.patch(content, update=update)
    except TypeError:
        patched = mod_ss.patch(content)
    return patched, (patched != content)


def patch_apps_filter_base(content: str, update: bool = False) -> tuple[str, bool]:
    if mod_af is None:
        raise ValueError("patch-appsfilter-a17.py required for AppsFilterBase patch but unavailable")
    return mod_af.patch(content)


def patch_accessibility_manager_service(content: str, update: bool = False) -> tuple[str, bool]:
    if mod_a11y is None:
        raise ValueError("patch-accessibility-a17.py required for AccessibilityManagerService patch but unavailable")
    return mod_a11y.patch(content)


def _canonicalize_param_aliases(method_body: str, registers: int, param_count: int) -> str:
    """Replace v(R-P+N) aliases with pN so .registers bump doesn't corrupt them."""
    first_param_v = registers - param_count
    if first_param_v < 0 or registers + 1 > 65535:
        raise ValueError("unsupported register allocation")
    if _has_range_crossing_boundary(method_body, first_param_v):
        raise ValueError('unsupported register shift: /range crosses local/parameter boundary')
    # Register names inside strings/comments are data and must retain their bytes.
    parts = re.split(r'("(?:\\.|[^"\\])*"|#[^\n]*)', method_body)
    for index in range(0, len(parts), 2):
        for n in range(param_count):
            parts[index] = re.sub(rf'(?<![\w/$;>:])v{first_param_v + n}(?![\w/$;])', f'p{n}', parts[index])
    normalized = ''.join(parts)
    _verify_register_encoding(normalized, registers + 1, param_count)
    return normalized


def _verify_register_encoding(method_body: str, registers: int, param_count: int) -> None:
    """Reject stock operands whose encoding is invalid after a parameter shift."""
    for line in method_body.splitlines():
        instruction = _strip_data(line).strip()
        if not instruction or instruction.startswith(('.', ':')):
            continue
        opcode = instruction.split()[0]
        operands = re.split(r',\s*(?:L|\[)', instruction, maxsplit=1)[0]
        operands = re.sub(r'(?<![\w]):[\w$]+', '', operands)
        names = re.findall(r'\b([vp]\d+)\b', operands)
        narrow = (opcode in ('move', 'move-wide', 'move-object', 'const/4', 'array-length',
                             'rsub-int', 'add-int/lit16', 'mul-int/lit16', 'div-int/lit16',
                             'rem-int/lit16', 'and-int/lit16', 'or-int/lit16', 'xor-int/lit16',
                             'new-array', 'instance-of', 'if-eq', 'if-ne', 'if-lt',
                             'if-ge', 'if-gt', 'if-le')
                  or opcode.startswith(('iget', 'iput', 'neg-', 'not-'))
                  or '-to-' in opcode or opcode.endswith('/2addr')
                  or (opcode.startswith(('invoke-', 'filled-new-array')) and '/range' not in opcode))
        for index, name in enumerate(names):
            physical = int(name[1:]) + (registers - param_count if name.startswith('p') else 0)
            limit = 15 if narrow else 255
            if opcode.startswith(('invoke-', 'filled-new-array')) and '/range' in opcode or opcode.startswith('move') and opcode.endswith('/16'):
                limit = 65535
            elif opcode.startswith('move') and opcode.endswith('/from16') and index == 1:
                limit = 65535
            if physical > limit:
                raise ValueError(f"unsupported register shift: {opcode} operand {name} becomes v{physical}, encoding limit v{limit}")


def _generator_entry_offset(method_body: str, directive_end: int) -> int:
    """Locate the first instruction after parameter and annotation metadata."""
    offset = directive_end
    annotation_depth = 0
    for line in method_body[directive_end:].splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith(('.annotation ', '.subannotation ')):
            annotation_depth += 1
        elif stripped.startswith(('.end annotation', '.end subannotation')):
            annotation_depth -= 1
        elif annotation_depth == 0 and stripped and not stripped.startswith(('#', '.param ', '.end param', '.line ', '.local ', '.end local', '.restart local', '.prologue', '.epilogue')):
            if stripped.startswith('.'):
                raise ValueError(f'unsupported generateKeyPair metadata: {stripped}')
            if stripped.startswith(':'):
                raise ValueError('unsupported generateKeyPair entry label: hook could be bypassed')
            return offset
        offset += len(line)
    raise ValueError('generateKeyPair stock instructions not found')


def _remove_legacy_register_hook(body: str, pattern: re.Pattern, param_count: int) -> str:
    """Remove only a complete block that owns the last allocated local."""
    directive = re.search(r'\.(registers|locals)\s+(\d+)', body)
    blocks = list(pattern.finditer(body))
    if directive is None or len(blocks) != 1 or int(directive[2]) < 1:
        raise ValueError('unsupported update: no single recognized legacy hook block')
    block = blocks[0]
    if block.start() < directive.end():
        raise ValueError('unsupported update: legacy hook precedes register directive')
    registers = re.findall(r'(?m)^\s*(?:move-result-object|move-result|return-object|return|if-eqz)\s+([vp]\d+)', block.group())
    scratch = int(directive[2]) - (param_count if directive[1] == 'registers' else 0) - 1
    if not registers or set(registers) != {f'v{scratch}'}:
        raise ValueError('unsupported update: legacy hook does not own the last local')
    labels = re.findall(r'(?m)^\s*(:[\w$]+)\s*$', block.group())
    branch = re.search(r'if-eqz\s+[vp]\d+,\s*(:[\w$]+)', block.group())
    if len(labels) != 1 or branch is None or branch[1] != labels[0]:
        raise ValueError('unsupported update: unrecognized legacy stock fallback')
    remainder = body[:block.start()] + body[block.end():]
    instructions = re.sub(r'"(?:\\.|[^"\\])*"|#[^\n]*', '', remainder)
    if re.search(re.escape(labels[0]) + r'(?![\w$])', instructions):
        raise ValueError('unsupported update: legacy fallback label is referenced by stock code')
    if re.search(rf'(?<![\w/$;>:])v{scratch}(?![\w/$;])', instructions):
        raise ValueError('unsupported update: legacy scratch is referenced by stock code')
    return (remainder[:directive.start()] + f'.{directive[1]} {int(directive[2]) - 1}'
            + remainder[directive.end():])



def patch_keystore_generator(content: str, update: bool = False) -> tuple[str, bool]:
    nl = "\r\n" if "\r\n" in content else "\n"
    anchor = re.search(
        r'(?m)^\.method[^\r\n]* ' + re.escape("generateKeyPair()Ljava/security/KeyPair;") + r'[ \t\r]*$',
        content,
    )
    if anchor is None:
        raise ValueError("generateKeyPair() anchor method not found in KeyPairGeneratorSpi")
    start = anchor.start()
    end = content.find('.end method', start)
    if end == -1:
        raise ValueError("unterminated generateKeyPair method in KeyPairGeneratorSpi")

    method_body = content[start:end]
    if "KaoriosHook;->initGenerateSoftwareKeyPair" in method_body:
        try:
            verify_target_content('AndroidKeyStoreKeyPairGeneratorSpi.smali', content)
            return content, False
        except ValueError:
            if not update:
                raise
        hook_re = re.compile(
            r'(?m)^[ \t]*invoke-static(?:/range)?[^\r\n]*KaoriosHook;->initGenerateSoftwareKeyPair[^\r\n]*\r?\n'
            r'[ \t]*move-result-object\s+[vp]\d+[ \t]*\r?\n'
            r'(?:\s*\r?\n)*'
            r'[ \t]*if-eqz[^\r\n]*\r?\n'
            r'[ \t]*return-object\s+[vp]\d+[ \t]*\r?\n'
            r'(?:\s*\r?\n)*'
            r'[ \t]*:cond_kaorios_gen_stock[^\r\n]*(?:\r?\n)?'
        )
        stripped_body = _remove_legacy_register_hook(method_body, hook_re, 1)
        stripped_content = content[:start] + stripped_body + content[end:]
        return patch_keystore_generator(stripped_content, update=False)

    # Strip conflicting vendor/ROM initGenerateSoftwareKeyPair hook (e.g., NTHooks) before injecting ours.
    if "->initGenerateSoftwareKeyPair(Ljava/lang/Object;)Ljava/security/KeyPair;" in method_body:
        vendor_gen_hook_re = re.compile(
            r'(?m)^[ \t]*invoke-static(?:/range)?\s*\{p0(?:\s*\.\.\s*p0)?\},\s*'
            r'L[^\s;]+;->initGenerateSoftwareKeyPair\(Ljava/lang/Object;\)Ljava/security/KeyPair;[^\r\n]*\r?\n'
            r'(?:[ \t]*\.(?:line|local|end local|restart local)[^\r\n]*\r?\n|[ \t]*\r?\n)*'
            r'[ \t]*move-result-object\s+[vp]\d+[ \t]*\r?\n'
            r'(?:[ \t]*\.(?:line|local|end local|restart local)[^\r\n]*\r?\n|[ \t]*\r?\n)*'
            r'[ \t]*if-eqz[^\r\n]*\r?\n'
            r'(?:[ \t]*\.(?:line|local|end local|restart local)[^\r\n]*\r?\n|[ \t]*\r?\n)*'
            r'[ \t]*return-object\s+[vp]\d+[ \t]*\r?\n'
            r'(?:[ \t]*\.(?:line|local|end local|restart local)[^\r\n]*\r?\n|[ \t]*\r?\n)*'
            r'[ \t]*:[\w$]+[^\r\n]*(?:\r?\n)?'
        )
        if len(vendor_gen_hook_re.findall(method_body)) == 1:
            stripped_body = _remove_legacy_register_hook(method_body, vendor_gen_hook_re, 1)
            stripped_content = content[:start] + stripped_body + content[end:]
            return patch_keystore_generator(stripped_content, update=False)

    match = re.search(r'\.(registers|locals)\s+(\d+)', method_body)
    if not match:
        raise ValueError(".registers or .locals directive not found in generateKeyPair")

    directive = match.group(1)
    old_reg = int(match.group(2))
    new_reg = old_reg + 1

    if directive == "registers":
        # generateKeyPair() is a virtual (non-static) method with 1 implicit param (p0=this)
        method_body = _canonicalize_param_aliases(method_body, old_reg, 1)
        v_target = f"v{new_reg - 2}"
        p0_num = new_reg - 1
    else:
        method_body = _canonicalize_param_aliases(method_body, old_reg + 1, 1)
        v_target = f"v{old_reg}"
        p0_num = old_reg + 1

    lbl = _unique_label(":cond_kaorios_gen_stock", method_body)
    if p0_num > 15:
        invoke_str = "invoke-static/range {p0 .. p0}, Landroid/security/kaorios/KaoriosHook;->initGenerateSoftwareKeyPair(Ljava/lang/Object;)Ljava/security/KeyPair;"
    else:
        invoke_str = "invoke-static {p0}, Landroid/security/kaorios/KaoriosHook;->initGenerateSoftwareKeyPair(Ljava/lang/Object;)Ljava/security/KeyPair;"

    new_directive = re.search(r'\.(registers|locals)\s+(\d+)', method_body)
    if new_directive is None:
        raise ValueError("register directive missing after canonicalization in generateKeyPair")
    inject = (
        f"{nl}    {invoke_str}{nl}"
        f"    move-result-object {v_target}{nl}{nl}"
        f"    if-eqz {v_target}, {lbl}{nl}"
        f"    return-object {v_target}{nl}{nl}"
        f"    {lbl}{nl}"
    )
    entry = _generator_entry_offset(method_body, new_directive.end())
    new_body = (
        method_body[:new_directive.start()] + f".{directive} {new_reg}"
        + method_body[new_directive.end():entry] + inject + method_body[entry:]
    )
    return content[:start] + new_body + content[end:], True


def _patch_certificate_chain(content: str) -> tuple[str, bool]:
    nl = "\r\n" if "\r\n" in content else "\n"
    anchor = re.search(
        r'(?m)^\.method[^\r\n]* engineGetCertificateChain\(Ljava/lang/String;\)\[Ljava/security/cert/Certificate;[ \t\r]*$',
        content,
    )
    start = anchor.start() if anchor else -1
    if start == -1:
        raise ValueError("engineGetCertificateChain anchor method not found in KeyStoreSpi")
    end = content.find('.end method', start)
    if end == -1:
        raise ValueError("unterminated engineGetCertificateChain method in KeyStoreSpi")

    method_body = content[start:end]
    one_arg = ("Landroid/security/kaorios/KaoriosHook;->CertificateChainIfNeeded"
               "([Ljava/security/cert/Certificate;)[Ljava/security/cert/Certificate;")
    three_arg = ("Landroid/security/kaorios/KaoriosHook;->CertificateChainIfNeeded"
                 "(Ljava/lang/Object;Ljava/lang/String;[Ljava/security/cert/Certificate;)"
                 "[Ljava/security/cert/Certificate;")
    debug_gap = r'(?:\s*\.(?:line|local|end local|restart local|param)[^\r\n]*\r?\n|\s*\r?\n)*\s*'

    reg_match = re.search(r'\.(registers|locals)\s+(\d+)', method_body)
    if not reg_match:
        raise ValueError("engineGetCertificateChain register directive not found")
    reg_count = int(reg_match.group(2))
    param_base = reg_count - 2 if reg_match.group(1) == "registers" else reg_count
    if param_base + 1 > 15:
        raise ValueError("engineGetCertificateChain: p0/p1 exceed non-range invoke limit")

    def physical(register: str) -> int:
        return param_base + int(register[1:]) if register.startswith('p') else int(register[1:])

    if one_arg in method_body or three_arg in method_body:
        call = re.compile(
            r'(?P<indent>[ \t]*)invoke-static(?:/range)?\s*\{(?P<args>[^}]*)\}\s*,\s*'
            r'Landroid/security/kaorios/KaoriosHook;->CertificateChainIfNeeded'
            r'\([^)]*\)\[Ljava/security/cert/Certificate;')
        calls = list(call.finditer(method_body))
        if len(calls) != 1:
            raise ValueError(
                f"engineGetCertificateChain: expected one covered chain hook, found {len(calls)}")
        match = calls[0]
        args = [item.strip() for item in match.group('args').split(',')]
        if len(args) == 3:
            if args[0] != 'p0' or args[1] != 'p1':
                raise ValueError("engineGetCertificateChain: unexpected three-argument hook registers")
            already = True
        elif len(args) == 1:
            already = False
        else:
            raise ValueError("engineGetCertificateChain: unsupported chain hook registers")
        array = args[-1]
        if not re.fullmatch(r'[vp]\d+', array) or physical(array) > 15:
            raise ValueError("engineGetCertificateChain: chain register exceeds non-range invoke limit")
        pair = re.compile(
            re.escape(f"invoke-static {{p0, p1, {array}}}, {three_arg}")
            + debug_gap + r'move-result-object\s+(?P<result>[vp]\d+)'
            + debug_gap + r'return-object\s+(?P<ret>[vp]\d+)')
        if already:
            found = pair.search(method_body)
            if not found or found.group('ret') != array:
                raise ValueError("engineGetCertificateChain: three-argument hook is not at the return boundary")
            if found.group('result') != array:
                repaired = method_body[:found.start('result')] + array + method_body[found.end('result'):]
                return content[:start] + repaired + content[end:], True
            return content, False
        invoke = f"invoke-static {{p0, p1, {array}}}, {three_arg}"
        new_body = method_body[:match.start()] + match.group('indent') + invoke + method_body[match.end():]
        found = pair.search(new_body)
        if not found or found.group('ret') != array:
            raise ValueError("engineGetCertificateChain: legacy hook does not dominate its return")
        if found.group('result') != array:
            new_body = new_body[:found.start('result')] + array + new_body[found.end('result'):]
        return content[:start] + new_body + content[end:], True

    # Strip conflicting vendor/ROM CertificateChainIfNeeded hook (e.g., NTHooks) between aput-object and return-object.
    vendor_hook_pattern = re.compile(
        r'(?P<prefix>aput-object\s+[vp]\d+,\s*(?P<array>[vp]\d+),\s*[vp]\d+'
        r'(?:[ \t]*\.(?:line|local|end local|restart local)[^\r\n]*\r?\n|[ \t]*\r?\n)*)'
        r'[ \t]*invoke-static(?:/range)?\s*\{[^}]*\}\s*,\s*'
        r'L[^\s;]+;->CertificateChainIfNeeded\([^)]*\)\[Ljava/security/cert/Certificate;'
        r'(?:[ \t]*\.(?:line|local|end local|restart local)[^\r\n]*\r?\n|[ \t]*\r?\n)*'
        r'[ \t]*move-result-object\s+(?P=array)[ \t]*\r?\n'
        r'(?P<suffix>(?:[ \t]*\.(?:line|local|end local|restart local)[^\r\n]*\r?\n|[ \t]*\r?\n)*'
        r'[ \t]*return-object\s+(?P=array))'
    )
    normalized_body = vendor_hook_pattern.sub(lambda m: m.group('prefix') + m.group('suffix'), method_body)

    # The actual A13-A17 methods have two null returns and one populated
    # certificate array return. Match the leaf insertion immediately before
    # that return; a loop's earlier aput-object is not a safe hook point.
    pattern = re.compile(
        r'(?P<aput>aput-object\s+[vp]\d+,\s*(?P<array>[vp]\d+),\s*[vp]\d+)'
        r'(?P<gap>(?:[ \t]*\.(?:line|local|end local|restart local)[^\r\n]*\r?\n|[ \t]*\r?\n)*)'
        r'[ \t]*(?P<ret>return-object\s+(?P=array))'
    )
    matches = list(pattern.finditer(normalized_body))
    returns = re.findall(r'(?m)^[ \t]*return-object[ \t]+([vp]\d+)[ \t]*(?:#[^\r\n]*)?[ \t\r]*$', normalized_body)

    # Coexist mode for custom ROM trampolines (e.g., ProjectRYU).
    if not matches:
        ryu_target = (
            "Landroid/security/keystore2/AndroidKeyStoreSpi;->projectryu$stock$engineGetCertificateChain"
            "(Ljava/lang/String;)[Ljava/security/cert/Certificate;"
        )
        trampoline_pattern = re.compile(
            r'invoke-direct(?:/range)?\s*\{[^}]*\}\s*,\s*'
            + re.escape(ryu_target)
            + debug_gap + r'move-result-object\s+(?P<array>[vp]\d+)'
            + debug_gap + r'(?P<ret>return-object\s+(?P=array))'
        )
        trampoline_matches = list(trampoline_pattern.finditer(normalized_body))
        if len(trampoline_matches) != 1 or len(returns) != 1:
            raise ValueError("engineGetCertificateChain: leaf-array return not found")
        tm = trampoline_matches[0]
        array = tm.group('array')
        if physical(array) > 15:
            raise ValueError("engineGetCertificateChain: chain register exceeds non-range invoke limit")
        inject = f"invoke-static {{p0, p1, {array}}}, {three_arg}{nl}    move-result-object {array}{nl}    "
        new_body = normalized_body[:tm.start('ret')] + inject + normalized_body[tm.start('ret'):]
        return content[:start] + new_body + content[end:], True

    if len(returns) == 3 and len(matches) == 1:
        null_reg = returns[0]
        if returns != [null_reg, matches[0].group('array'), null_reg] or not re.search(
            rf'const/4\s+{null_reg},\s*0x0\b', normalized_body[:matches[0].start()]
        ):
            raise ValueError("engineGetCertificateChain: unsupported null-return layout")
    elif len(returns) != len(matches):
        raise ValueError("engineGetCertificateChain: unsupported return layout")

    new_body = normalized_body
    for match in reversed(matches):
        array = match.group('array')
        if physical(array) > 15:
            raise ValueError("engineGetCertificateChain: chain register exceeds non-range invoke limit")
        invoke = f"invoke-static {{p0, p1, {array}}}, {three_arg}"
        inject = f"{invoke}{nl}    move-result-object {array}{nl}    "
        new_body = new_body[:match.start('ret')] + inject + new_body[match.start('ret'):]
    return content[:start] + new_body + content[end:], True


def patch_keystore_spi(content: str, update: bool = False) -> tuple[str, bool]:
    content, changed = _patch_certificate_chain(content)
    nl = "\r\n" if "\r\n" in content else "\n"
    signature = "engineGetCertificate(Ljava/lang/String;)Ljava/security/cert/Certificate;"
    anchor = re.search(r'(?m)^\.method[^\r\n]* ' + re.escape(signature) + r'[ \t\r]*$', content)
    start = anchor.start() if anchor else -1
    if start == -1:
        raise ValueError("engineGetCertificate anchor method not found in KeyStoreSpi")
    end = content.find('.end method', start)
    if end == -1:
        raise ValueError("unterminated engineGetCertificate method in KeyStoreSpi")
    body = content[start:end]
    if '->engineGetCertificateChain(Ljava/lang/String;)[Ljava/security/cert/Certificate;' in body:
        verify_target_content('AndroidKeyStoreSpi.smali', content)
        return content, changed
    directive = re.search(r'\.(registers|locals)\s+(\d+)', body)
    if not directive:
        raise ValueError("engineGetCertificate register directive not found")
    locals_count = int(directive.group(2)) - (2 if directive.group(1) == 'registers' else 0)
    if locals_count < 2:
        raise ValueError("engineGetCertificate requires two existing local registers")
    nl_after = body.find('\n', directive.end())
    dir_end = len(body) if nl_after < 0 else nl_after + 1
    inject_at = _scratch_entry_offset(body, dir_end)
    label = _unique_label(':kaorios_certificate_stock', body)
    inject = (
        f"    invoke-virtual/range {{p0 .. p1}}, "
        f"Landroid/security/keystore2/AndroidKeyStoreSpi;->engineGetCertificateChain"
        f"(Ljava/lang/String;)[Ljava/security/cert/Certificate;{nl}"
        f"    move-result-object v0{nl}"
        f"    if-eqz v0, {label}{nl}"
        f"    array-length v1, v0{nl}"
        f"    if-eqz v1, {label}{nl}"
        f"    const/4 v1, 0x0{nl}"
        f"    aget-object v0, v0, v1{nl}"
        f"    return-object v0{nl}"
        f"    {label}{nl}"
    )
    body = body[:inject_at] + inject + body[inject_at:]
    return content[:start] + body + content[end:], True


INSTRUMENTATION_HOOK_RE = re.compile(
    r'(?m)^[ \t]*invoke-static(?:/range)?\s*\{[vp]\d+(?:\s*\.\.\s*[vp]\d+)?\},\s*'
    r'Landroid/security/kaorios/KaoriosHook;->initContext\(Landroid/content/Context;\)V[ \t]*(?:#[^\r\n]*)?[ \t\r]*$'
)
INSTRUMENTATION_RETURN_RE = re.compile(r'(?m)^[ \t]*return-object[ \t]+[vp]\d+[ \t]*(?:#[^\r\n]*)?[ \t\r]*$')
INSTRUMENTATION_ANY_RETURN_RE = re.compile(r'(?m)^([ \t]*)(return-object[ \t]+[vp]\d+[ \t]*(?:#[^\r\n]*)?[ \t\r]*)$')
INSTRUMENTATION_WRITE_DEST_OPCODE = (
    r'(?:move(?:-(?:object|wide|result|result-object|result-wide|exception))?(?:/(?:from16|16))?'
    r'|const(?:[/-][a-z0-9]+)*'
    r'|new-(?:instance|array)'
    r'|[isa]get(?:-[a-z0-9]+)*'
    r'|check-cast'
    r'|array-length|instance-of'
    r'|cmp[a-z-]*'
    r'|(?:add|sub|mul|div|rem|and|or|xor|shl|shr|ushr|rsub|neg|not)-[a-z0-9/-]+'
    r'|[a-z]+-to-[a-z]+)'
)


def _instr_is_reg_written(method_body: str, reg: str) -> bool:
    pat = re.compile(
        rf'(?m)^[ \t]*{INSTRUMENTATION_WRITE_DEST_OPCODE}[ \t]+{re.escape(reg)}(?:[ \t]*,|(?=[ \t]*(?:#|$)))'
    )
    return any(pat.search(_strip_data(raw)) for raw in method_body.splitlines())


def _instr_find_preserved_context_reg(method_body: str, param: str) -> str | None:
    save_re = re.compile(
        rf'(?m)^[ \t]*move-object(?:/16|/from16)?[ \t]+(v\d+)[ \t]*,[ \t]*{re.escape(param)}[ \t]*$'
    )
    for m in save_re.finditer(method_body):
        saved_reg = m.group(1)
        line_start = method_body.rfind('\n', 0, m.start())
        line_start = 0 if line_start < 0 else line_start + 1
        line_end = method_body.find('\n', m.end())
        line_end = len(method_body) if line_end < 0 else line_end
        before_save = method_body[:line_start]
        if _instr_is_reg_written(before_save, param):
            continue
        after_save = method_body[line_end:]
        if _instr_is_reg_written(before_save, saved_reg) or _instr_is_reg_written(after_save, saved_reg):
            continue
        return saved_reg
    return None


def _instr_allowed_context_regs(method_body: str, param: str) -> set[str]:
    preserved = _instr_find_preserved_context_reg(method_body, param)
    if _instr_is_reg_written(method_body, param):
        return {preserved} if preserved else set()
    res = {param}
    if preserved:
        res.add(preserved)
    return res


def _instr_resolve_context_slot(method_header: str, method_name: str, param: str) -> int:
    is_static = "Class;" in method_name and bool(re.search(r'\bstatic\b', method_header))
    expected = 1 if is_static else (2 if "Class;" in method_name else 3)
    if f"p{expected}" != param:
        raise ValueError(f"Instrumentation: unexpected context param {param} for {method_header}")
    return expected


def _instr_is_method_hooks_valid(method_body: str, param: str) -> bool:
    returns = list(INSTRUMENTATION_RETURN_RE.finditer(method_body))
    hooks = list(INSTRUMENTATION_HOOK_RE.finditer(method_body))
    if not returns or len(returns) != len(hooks):
        return False
    allowed = _instr_allowed_context_regs(method_body, param)
    if not allowed:
        return False
    for ret, hook in zip(returns, hooks):
        args_m = re.search(r'\{([^}]*)\}', hook.group())
        if args_m is None:
            return False
        args = args_m.group(1).replace(' ', '')
        if not any(args in (r, f'{r}..{r}') for r in allowed):
            return False
        if hook.end() > ret.start() or method_body[hook.end():ret.start()].strip():
            return False
    return True


def patch_instrumentation(content: str, update: bool = False) -> tuple[str, bool]:
    def patch_method(text: str, method_name: str, default_param: str, do_update: bool) -> tuple[str, bool]:
        nl = "\r\n" if "\r\n" in text else "\n"
        anchor = re.search(r'(?m)^\.method[^\r\n]* ' + re.escape(method_name) + r'[ \t\r]*$', text)
        if anchor is None:
            raise ValueError(f"{method_name} anchor method not found in Instrumentation")
        start = anchor.start()
        end = text.find('.end method', start)
        if end == -1:
            raise ValueError(f"unterminated {method_name} method in Instrumentation")

        method_body = text[start:end]
        header = method_body.splitlines()[0]
        param = "p1" if ("Class;" in method_name and re.search(r'\bstatic\b', header)) else default_param

        if INSTRUMENTATION_HOOK_RE.search(method_body):
            if _instr_is_method_hooks_valid(method_body, param):
                return text, False
            if not do_update:
                raise ValueError('Instrumentation: initContext must directly dominate each return')
            stripped_body = INSTRUMENTATION_HOOK_RE.sub('', method_body)
            clean_text = text[:start] + stripped_body + text[end:]
            patched, _ = patch_method(clean_text, method_name, param, False)
            return patched, True

        needs_preserve = _instr_is_reg_written(method_body, param)
        new_body = method_body
        if needs_preserve:
            param_types, _ = _parse_method_param_types(header)
            slot = _instr_resolve_context_slot(header, method_name, param)
            new_body, _base, _scratch, _inject_at, saved = _normalize_with_preserved(
                method_body, param_types, 0, [slot]
            )
            saved_idx = saved[slot]
            context_reg = f"v{saved_idx}"
            real_reg_num = saved_idx
        else:
            context_reg = param
            reg_match = re.search(r'\.(registers|locals)\s+(\d+)', method_body)
            real_reg_num = 0
            if reg_match:
                directive = reg_match.group(1)
                count = int(reg_match.group(2))
                param_num = int(param[1:])
                if directive == "registers":
                    p_count = (2 if param == "p1" else 3) if "Class;" in method_name else 4
                    real_reg_num = count - p_count + param_num
                else:
                    real_reg_num = count + param_num

        matches = list(INSTRUMENTATION_ANY_RETURN_RE.finditer(new_body))
        if not matches:
            raise ValueError(f"return-object not found in {method_name}")

        if real_reg_num > 15:
            invoke_str = f"invoke-static/range {{{context_reg} .. {context_reg}}}, Landroid/security/kaorios/KaoriosHook;->initContext(Landroid/content/Context;)V"
        else:
            invoke_str = f"invoke-static {{{context_reg}}}, Landroid/security/kaorios/KaoriosHook;->initContext(Landroid/content/Context;)V"

        for m in reversed(matches):
            indent, ret_line = m.group(1), m.group(2)
            inject = f"{indent}{invoke_str}{nl}{nl}{indent}{ret_line}"
            new_body = new_body[:m.start()] + inject + new_body[m.end():]
        return text[:start] + new_body + text[end:], True

    content, c1 = patch_method(content, "newApplication(Ljava/lang/Class;Landroid/content/Context;)Landroid/app/Application;", "p2", update)
    content, c2 = patch_method(content, "newApplication(Ljava/lang/ClassLoader;Ljava/lang/String;Landroid/content/Context;)Landroid/app/Application;", "p3", update)
    return content, (c1 or c2)


APM_INSTALLER_PKG_SIG = "getInstallerPackageName(Ljava/lang/String;)Ljava/lang/String;"
APM_INSTALLER_PKG_HOOK = (
    "Landroid/security/kaorios/KaoriosHook;->"
    "maybeSpoofInstallerPackageName(Ljava/lang/String;Ljava/lang/String;)Ljava/lang/String;"
)
APM_INSTALL_SOURCE_INFO_SIG = "getInstallSourceInfo(Ljava/lang/String;)Landroid/content/pm/InstallSourceInfo;"
APM_INSTALL_SOURCE_INFO_HOOK = (
    "Landroid/security/kaorios/KaoriosHook;->"
    "maybeSpoofInstallSourceInfo(Ljava/lang/Object;Ljava/lang/String;Landroid/content/pm/InstallSourceInfo;)"
    "Landroid/content/pm/InstallSourceInfo;"
)


def _patch_app_pkg_installer_methods(content: str) -> tuple[str, bool]:
    text = content
    changed = False

    span = _find_method_span_by_sig(text, APM_INSTALLER_PKG_SIG)
    if span is not None and APM_INSTALLER_PKG_HOOK not in span[2]:
        start, end, body = span
        norm_body, _base, s, _inject_at, saved = _normalize_with_preserved(body, ["obj", "obj"], 2, [1])
        pkg_reg = saved[1]
        patched_body, _ = _inject_before_object_returns(
            norm_body,
            lambda reg, indent, nl: (
                f"{indent}move-object/16 v{s}, v{pkg_reg}{nl}"
                f"{indent}move-object/16 v{s + 1}, {reg}{nl}"
                f"{indent}invoke-static/range {{v{s} .. v{s + 1}}}, {APM_INSTALLER_PKG_HOOK}{nl}"
                f"{indent}move-result-object {reg}{nl}"
            ),
        )
        text = text[:start] + patched_body + text[end - len(".end method"):]
        changed = True

    span = _find_method_span_by_sig(text, APM_INSTALL_SOURCE_INFO_SIG)
    if span is not None and APM_INSTALL_SOURCE_INFO_HOOK not in span[2]:
        start, end, body = span
        norm_body, _base, s, _inject_at, saved = _normalize_with_preserved(body, ["obj", "obj"], 3, [0, 1])
        self_reg = saved[0]
        pkg_reg = saved[1]
        patched_body, _ = _inject_before_object_returns(
            norm_body,
            lambda reg, indent, nl: (
                f"{indent}move-object/16 v{s}, v{self_reg}{nl}"
                f"{indent}move-object/16 v{s + 1}, v{pkg_reg}{nl}"
                f"{indent}move-object/16 v{s + 2}, {reg}{nl}"
                f"{indent}invoke-static/range {{v{s} .. v{s + 2}}}, {APM_INSTALL_SOURCE_INFO_HOOK}{nl}"
                f"{indent}move-result-object {reg}{nl}"
            ),
        )
        text = text[:start] + patched_body + text[end - len(".end method"):]
        changed = True

    return text, changed


def patch_app_pkg_manager(content: str, update: bool = False) -> tuple[str, bool]:
    nl = "\r\n" if "\r\n" in content else "\n"
    pattern = r'(\.method[^\r\n]*?hasSystemFeature\(Ljava/lang/String;I\)Z.*?^[ \t]*\.end method[ \t\r]*)'
    match = re.search(pattern, content, flags=re.DOTALL | re.MULTILINE)
    if not match:
        raise ValueError("hasSystemFeature(Ljava/lang/String;I)Z method not found in ApplicationPackageManager")

    method_body = match.group(1)
    if "KaoriosHook;->hasSystemFeature" in method_body:
        try:
            upgraded, extra_changed = _patch_app_pkg_installer_methods(content)
            verify_target_content('ApplicationPackageManager.smali', upgraded)
            return upgraded, extra_changed
        except ValueError:
            if not update:
                raise
        hook_re = re.compile(
            r'(?m)^[ \t]*invoke-static(?:/range)?[^\r\n]*KaoriosHook;->hasSystemFeature[^\r\n]*\r?\n'
            r'[ \t]*move-result-object\s+[vp]\d+[ \t]*\r?\n'
            r'(?:\s*\r?\n)*'
            r'[ \t]*if-eqz[^\r\n]*\r?\n'
            r'[ \t]*invoke-virtual(?:/range)?[^\r\n]*Boolean;->booleanValue\(\)Z[ \t]*\r?\n'
            r'[ \t]*move-result\s+[vp]\d+[ \t]*\r?\n'
            r'[ \t]*return\s+[vp]\d+[ \t]*\r?\n'
            r'(?:\s*\r?\n)*'
            r'[ \t]*:cond_kaorios_feature_stock[^\r\n]*(?:\r?\n)?'
        )
        stripped_body = _remove_legacy_register_hook(method_body, hook_re, 3)
        stripped_content = content[:match.start()] + stripped_body + content[match.end():]
        return patch_app_pkg_manager(stripped_content, update=False)

    reg_match = re.search(r'\.(registers|locals)\s+(\d+)([^\r\n]*)', method_body)
    if not reg_match:
        raise ValueError(".registers or .locals directive not found in hasSystemFeature")

    directive = reg_match.group(1)
    old_count = int(reg_match.group(2))
    new_count = old_count + 1

    if directive == "locals":
        scratch = f"v{old_count}"
        method_body = _canonicalize_param_aliases(method_body, old_count + 3, 3)
        scratch_num = old_count
        p1_num = old_count + 2
        p2_num = old_count + 3
    else:
        param_count = 3  # p0=this, p1=String, p2=int
        method_body = _canonicalize_param_aliases(method_body, old_count, param_count)
        scratch_num = new_count - param_count - 1
        scratch = f"v{scratch_num}"
        p1_num = new_count - param_count + 1
        p2_num = new_count - param_count + 2

    if not 0 <= scratch_num <= 255:
        raise ValueError(f"ApplicationPackageManager: scratch register v{scratch_num} exceeds 8-bit encoding limit")
    if p1_num > 65535 or p2_num > 65535:
        raise ValueError("ApplicationPackageManager: parameter registers exceed 16-bit encoding limit")

    updated_reg_match = re.search(r'\.(registers|locals)\s+(\d+)([^\r\n]*)', method_body)
    if not updated_reg_match:
        raise ValueError(".registers or .locals directive missing after canonicalization in hasSystemFeature")
    new_directive = f".{directive} {new_count}{updated_reg_match.group(3)}"
    lbl = _unique_label(":cond_kaorios_feature_stock", method_body)

    if p1_num > 15 or p2_num > 15:
        invoke_static_str = "invoke-static/range {p1 .. p2}, Landroid/security/kaorios/KaoriosHook;->hasSystemFeature(Ljava/lang/String;I)Ljava/lang/Boolean;"
    else:
        invoke_static_str = "invoke-static {p1, p2}, Landroid/security/kaorios/KaoriosHook;->hasSystemFeature(Ljava/lang/String;I)Ljava/lang/Boolean;"

    if scratch_num > 15:
        invoke_virtual_str = f"invoke-virtual/range {{{scratch} .. {scratch}}}, Ljava/lang/Boolean;->booleanValue()Z"
    else:
        invoke_virtual_str = f"invoke-virtual {{{scratch}}}, Ljava/lang/Boolean;->booleanValue()Z"

    with_directive = method_body[:updated_reg_match.start()] + new_directive + method_body[updated_reg_match.end():]
    dir_end = updated_reg_match.start() + len(new_directive)
    nl_after_dir = with_directive.find('\n', dir_end)
    line_end_after_dir = len(with_directive) if nl_after_dir < 0 else nl_after_dir + 1
    inject_at = _scratch_entry_offset(with_directive, line_end_after_dir)
    inject = (
        f"    {invoke_static_str}{nl}"
        f"    move-result-object {scratch}{nl}{nl}"
        f"    if-eqz {scratch}, {lbl}{nl}"
        f"    {invoke_virtual_str}{nl}"
        f"    move-result {scratch}{nl}"
        f"    return {scratch}{nl}{nl}"
        f"    {lbl}{nl}"
    )
    new_method = with_directive[:inject_at] + inject + with_directive[inject_at:]
    updated_content = content[:match.start()] + new_method + content[match.end():]
    final_content, _ = _patch_app_pkg_installer_methods(updated_content)
    verify_target_content('ApplicationPackageManager.smali', final_content)
    return final_content, True


NAME_VALUE_METHOD = 'getStringForUser(Landroid/content/ContentResolver;Ljava/lang/String;I)Ljava/lang/String;'
NAME_VALUE_HOOK = ('Landroid/security/kaorios/KaoriosHook;->shouldHideDevStatusFromNameValueCache'
                   '(Landroid/content/ContentResolver;Ljava/lang/String;I)Ljava/lang/String;')
NAME_VALUE_LEGACY_BOOL = ('Landroid/security/kaorios/KaoriosHook;->shouldHideDevStatusFromNameValueCache'
                          '(Landroid/content/ContentResolver;Ljava/lang/String;I)Z')
_NV_WS_OR_META = r'(?:\s|(?:(?:#|\.(?:line|local|end local|restart local)\b)[^\r\n]*))+'
_NV_ENTRY_WS_OR_META = r'(?:\s|(?:(?:#|\.(?:line|local|end local|restart local|prologue|epilogue)\b)[^\r\n]*))*'
_NV_LEGACY_HOOK_RE = re.compile(
    r'(?m)^\s*invoke-static(?:/range)?[ \t]+\{[^}\r\n]*\},[ \t]*'
    + re.escape(NAME_VALUE_LEGACY_BOOL) + r'[ \t]*(?:#[^\r\n]*)?[ \t\r]*$'
)
_NV_LEGACY_NULL_GUARD_RE = re.compile(r'^if-eqz\s+p[12],\s*(:[\w$-]+)(?:\s*#.*)?$')
_NV_LEGACY_INVOKE_P1_P3_RE = re.compile(
    r'^invoke-static(?:/range)?\s*\{(?:p1,\s*p2,\s*p3|p1\s*\.\.\s*p3)\},\s*'
    + re.escape(NAME_VALUE_LEGACY_BOOL) + r'(?:\s*#.*)?$'
)
_NV_MOVE_RESULT_RE = re.compile(r'^move-result\s+([vp]\d+)(?:\s*#.*)?$')
_NV_IF_EQZ_RE = re.compile(r'^if-eqz\s+([vp]\d+),\s*(:[\w$-]+)(?:\s*#.*)?$')
_NV_IF_NEZ_RE = re.compile(r'^if-nez\s+([vp]\d+),\s*(:[\w$-]+)(?:\s*#.*)?$')
_NV_GOTO_RE = re.compile(r'^goto(?:/16|/32)?\s+(:[\w$-]+)(?:\s*#.*)?$')
_NV_LABEL_DEF_RE = re.compile(r'^(:[\w$-]+)(?:\s*#.*)?$')
_NV_LABEL_TOKEN_RE = re.compile(r':[A-Za-z0-9_$-]+')
_NV_CONST_STRING_RE = re.compile(r'^const-string(?:/jumbo)?\s+[vp]\d+,\s*"(?:[^"\\]|\\.)*"(?:\s*#.*)?$')
_NV_CONST_ZERO_RE = re.compile(r'^const/4\s+[vp]\d+,\s*0x0(?:\s*#.*)?$')
_NV_STRING_EQUALS_RE = re.compile(
    r'^invoke-virtual(?:/range)?\s*\{[^}]*\},\s*Ljava/lang/String;->equals\(Ljava/lang/Object;\)Z(?:\s*#.*)?$'
)
_NV_RETURN_OBJECT_RE = re.compile(r'^return-object\s+[vp]\d+(?:\s*#.*)?$')
_NV_UNCOND_EXIT_RE = re.compile(r'^(?:return(?:-wide|-object)?\b|throw\b|goto(?:/16|/32)?\b)')


def _nv_split_lines_with_spans(text: str) -> list[tuple[int, int, str]]:
    res: list[tuple[int, int, str]] = []
    pos = 0
    n = len(text)
    while pos < n:
        nl = text.find('\n', pos)
        end = n if nl < 0 else nl + 1
        res.append((pos, end, text[pos:end]))
        pos = end
    return res


def _nv_is_ignorable_meta(t: str) -> bool:
    return (
        not t
        or t.startswith('#')
        or t.startswith('.line ')
        or t.startswith('.local ')
        or t.startswith('.end local')
        or t.startswith('.restart local')
        or t.startswith('.prologue')
        or t.startswith('.epilogue')
    )


def _nv_next_real_line(lines: list[tuple[int, int, str]], start_idx: int) -> int | None:
    i = start_idx
    while i < len(lines):
        if not _nv_is_ignorable_meta(lines[i][2].strip()):
            return i
        i += 1
    return None


def _nv_is_safe_legacy_instr(t: str) -> bool:
    return bool(
        _NV_CONST_STRING_RE.match(t)
        or _NV_CONST_ZERO_RE.match(t)
        or _NV_STRING_EQUALS_RE.match(t)
        or _NV_MOVE_RESULT_RE.match(t)
        or _NV_RETURN_OBJECT_RE.match(t)
    )


def _nv_branch_target(t: str) -> str | None:
    m = _NV_IF_EQZ_RE.match(t) or _NV_IF_NEZ_RE.match(t)
    if m:
        return m.group(2)
    m = _NV_GOTO_RE.match(t)
    return m.group(1) if m else None


def _strip_legacy_boolean_entry_hook(body: str, entry_offset: int) -> str | None:
    if body.count('KaoriosHook;') != 1:
        return None
    lines = _nv_split_lines_with_spans(body)
    entry_line_idx = next((idx for idx, sp in enumerate(lines) if sp[0] >= entry_offset), None)
    if entry_line_idx is None:
        return None
    first_real = _nv_next_real_line(lines, entry_line_idx)
    if first_real is None:
        return None
    first_trim = lines[first_real][2].strip()

    guard_m = _NV_LEGACY_NULL_GUARD_RE.match(first_trim)
    guard_label = guard_m.group(1) if guard_m else None
    invoke_idx = _nv_next_real_line(lines, first_real + 1) if guard_label is not None else first_real
    if invoke_idx is None or not _NV_LEGACY_INVOKE_P1_P3_RE.match(lines[invoke_idx][2].strip()):
        return None

    move_idx = _nv_next_real_line(lines, invoke_idx + 1)
    if move_idx is None:
        return None
    move_m = _NV_MOVE_RESULT_RE.match(lines[move_idx][2].strip())
    if move_m is None:
        return None
    res_reg = move_m.group(1)

    branch_idx = _nv_next_real_line(lines, move_idx + 1)
    if branch_idx is None:
        return None
    branch_trim = lines[branch_idx][2].strip()

    # Case A: inline early return at entry via if-eqz <res_reg>, :stock
    eqz_m = _NV_IF_EQZ_RE.match(branch_trim)
    if eqz_m is not None:
        if eqz_m.group(1) != res_reg:
            return None
        stock_label = eqz_m.group(2)
        if guard_label is not None and guard_label != stock_label:
            return None
        if stock_label.startswith(':try_start_') or stock_label.startswith(':try_end_'):
            return None
        def_indices = [
            i for i, sp in enumerate(lines)
            if (lm := _NV_LABEL_DEF_RE.match(sp[2].strip())) is not None and lm.group(1) == stock_label
        ]
        if len(def_indices) != 1 or def_indices[0] <= branch_idx:
            return None
        stock_idx = def_indices[0]
        internal_labels: set[str] = set()
        for i in range(branch_idx + 1, stock_idx):
            t = lines[i][2].strip()
            if _nv_is_ignorable_meta(t):
                continue
            lm = _NV_LABEL_DEF_RE.match(t)
            if lm is None:
                continue
            lbl = lm.group(1)
            if lbl.startswith(':try_start_') or lbl.startswith(':try_end_'):
                return None
            internal_labels.add(lbl)
        allowed_labels = internal_labels | {stock_label}
        last_real_trim: str | None = None
        for i in range(branch_idx + 1, stock_idx):
            t = lines[i][2].strip()
            if _nv_is_ignorable_meta(t):
                continue
            lm = _NV_LABEL_DEF_RE.match(t)
            if lm is not None:
                if lm.group(1) not in internal_labels:
                    return None
                continue
            target = _nv_branch_target(t)
            if target is not None:
                if target not in allowed_labels:
                    return None
                last_real_trim = t
                continue
            if not _nv_is_safe_legacy_instr(t):
                return None
            last_real_trim = t
        if last_real_trim is None or not _NV_RETURN_OBJECT_RE.match(last_real_trim):
            return None
        outside = body[:lines[entry_line_idx][0]] + body[lines[stock_idx][1]:]
        outside_labels = set(_NV_LABEL_TOKEN_RE.findall(outside))
        if any(lbl in outside_labels for lbl in allowed_labels):
            return None
        return outside

    # Case B: outlined cold return via if-nez <res_reg>, :hide
    if guard_label is not None:
        return None
    nez_m = _NV_IF_NEZ_RE.match(branch_trim)
    if nez_m is None or nez_m.group(1) != res_reg:
        return None
    hide_label = nez_m.group(2)
    if hide_label.startswith(':try_start_') or hide_label.startswith(':try_end_'):
        return None
    def_indices = [
        i for i, sp in enumerate(lines)
        if (lm := _NV_LABEL_DEF_RE.match(sp[2].strip())) is not None and lm.group(1) == hide_label
    ]
    if len(def_indices) != 1 or def_indices[0] <= branch_idx:
        return None
    hide_idx = def_indices[0]

    prev_real_trim: str | None = None
    for idx in range(hide_idx - 1, branch_idx, -1):
        t = lines[idx][2].strip()
        if not _nv_is_ignorable_meta(t) and not _NV_LABEL_DEF_RE.match(t):
            prev_real_trim = t
            break
    if prev_real_trim is None or not _NV_UNCOND_EXIT_RE.search(prev_real_trim):
        return None

    tail_end_idx = hide_idx + 1
    seen_return = False
    last_tail_real: str | None = None
    tail_labels: set[str] = set()
    forward_targets: set[str] = set()
    while tail_end_idx < len(lines):
        t = lines[tail_end_idx][2].strip()
        if _nv_is_ignorable_meta(t):
            tail_end_idx += 1
            continue
        if t == '.end method':
            break
        lm = _NV_LABEL_DEF_RE.match(t)
        if lm is not None:
            lbl = lm.group(1)
            if lbl.startswith(':try_start_') or lbl.startswith(':try_end_'):
                if seen_return and lbl not in forward_targets:
                    break
                return None
            if seen_return and lbl not in forward_targets:
                break
            tail_labels.add(lbl)
            tail_end_idx += 1
            continue
        target = _nv_branch_target(t)
        if target is not None:
            forward_targets.add(target)
            last_tail_real = t
            tail_end_idx += 1
            continue
        if not _nv_is_safe_legacy_instr(t):
            return None
        if _NV_RETURN_OBJECT_RE.match(t):
            seen_return = True
        last_tail_real = t
        tail_end_idx += 1
    if not seen_return or last_tail_real is None or not _NV_RETURN_OBJECT_RE.match(last_tail_real):
        return None
    if not tail_labels.issuperset(forward_targets):
        return None
    remaining = (
        body[:lines[entry_line_idx][0]]
        + body[lines[branch_idx][1]:lines[hide_idx][0]]
        + body[lines[tail_end_idx - 1][1]:]
    )
    all_removed = tail_labels | {hide_label}
    remaining_labels = set(_NV_LABEL_TOKEN_RE.findall(remaining))
    if any(lbl in remaining_labels for lbl in all_removed):
        return None
    return remaining


def _name_value_entry(content: str) -> tuple[str, re.Match, int, int]:
    body = _extract_method_body(content, NAME_VALUE_METHOD, 'Settings$NameValueCache')
    header = body.splitlines()[0]
    if re.search(r'\b(static|abstract|native)\b', header):
        raise ValueError('unsupported NameValueCache method flags')
    directive = re.search(r'\.(registers|locals)\s+(\d+)', body)
    if directive is None:
        raise ValueError('NameValueCache register directive not found')
    registers = int(directive[2]) + (4 if directive[1] == 'locals' else 0)
    if not 5 <= registers <= 65535:
        raise ValueError('unsupported NameValueCache register allocation: entry needs a local')
    _verify_register_encoding(body, registers, 4)
    entry = _generator_entry_offset(body, directive.end())
    return body, directive, registers, entry


def patch_name_value_cache(content: str, update: bool = False) -> tuple[str, bool]:
    body, _, _, entry = _name_value_entry(content)
    if 'KaoriosHook;' in body:
        if _NV_LEGACY_HOOK_RE.search(body):
            stripped_body = _strip_legacy_boolean_entry_hook(body, entry)
            if stripped_body is not None and 'KaoriosHook;' not in stripped_body:
                return patch_name_value_cache(content.replace(body, stripped_body, 1), update=False)
        # Partial or foreign hooks are never removed speculatively, even on update.
        verify_target_content('Settings$NameValueCache.smali', content)
        return content, False
    nl = "\r\n" if "\r\n" in content else "\n"
    label = _unique_label(':cond_kaorios_settings_stock', body)
    inject = (f'{nl}    invoke-static/range {{p1 .. p3}}, {NAME_VALUE_HOOK}{nl}'
              f'    move-result-object v0{nl}'
              f'    if-eqz v0, {label}{nl}'
              f'    return-object v0{nl}{nl}'
              f'    {label}{nl}')
    patched = body[:entry] + inject + body[entry:]
    return content.replace(body, patched, 1), True


# ==========================================
# NEW v2.0.6.4 FRAMEWORK HOOKS
# ==========================================

KSL_CLASS_DESC = "Landroid/security/KeyStoreSecurityLevel;"
KSL_MAYBE_GEN_HOOK = (
    "Landroid/security/kaorios/KaoriosHook;->maybeGenerateKey("
    "Landroid/security/KeyStoreSecurityLevel;"
    "Landroid/system/keystore2/KeyDescriptor;"
    "Landroid/system/keystore2/KeyDescriptor;"
    "Ljava/util/Collection;I[BI)Landroid/system/keystore2/KeyMetadata;"
)
KSL_POST_GEN_HOOK = (
    "Landroid/security/kaorios/KaoriosHook;->postGenerateKey("
    "Landroid/system/keystore2/KeyDescriptor;"
    "Landroid/system/keystore2/KeyMetadata;)Landroid/system/keystore2/KeyMetadata;"
)
KSL_INIT_SIG = "<init>(Landroid/system/keystore2/IKeystoreSecurityLevel;)V"
KSL_GEN_SIG = (
    "generateKey(Landroid/system/keystore2/KeyDescriptor;"
    "Landroid/system/keystore2/KeyDescriptor;"
    "Ljava/util/Collection;I[B)Landroid/system/keystore2/KeyMetadata;"
)


def patch_keystore_security_level(content: str, update: bool = False) -> tuple[str, bool]:
    text = content
    changed = False
    nl = "\r\n" if "\r\n" in text else "\n"

    if "mSecurityLevelInt:I" not in text:
        field_decl = f".field private mSecurityLevelInt:I{nl}"
        m_pos = re.search(r'(?m)^(?:# (?:direct|virtual|instance) methods|\.method\b)', text)
        insert_at = m_pos.start() if m_pos else len(text)
        text = text[:insert_at] + field_decl + nl + text[insert_at:]
        changed = True

    init_span = _find_method_span_by_sig(text, KSL_INIT_SIG)
    if init_span is None:
        raise ValueError("KeyStoreSecurityLevel.<init> anchor method not found")
    init_start, init_end, ibody = init_span
    if f"{KSL_CLASS_DESC}->mSecurityLevelInt:I" not in ibody:
        dmatch = re.search(r'(?m)^([ \t]*)\.(locals|registers)[ \t]+(\d+)([^\r\n]*)', ibody)
        if dmatch is None:
            raise ValueError("KeyStoreSecurityLevel.<init>: register directive not found")
        cnt = int(dmatch.group(3))
        base = cnt if dmatch.group(2) == "locals" else cnt - 2
        ret_re = re.compile(r'(?m)^(?P<indent>[ \t]*)return-void\b[ \t]*(?:#[^\r\n]*)?[ \t\r]*$')
        if base < 2:
            norm_body, norm_base, norm_scratch, _inj, _saved = _normalize_for_scratch(ibody, ["obj", "obj"], 2)
            rets = list(ret_re.finditer(norm_body))
            if not rets:
                raise ValueError("KeyStoreSecurityLevel.<init>: return-void not found")
            ibody = norm_body
            for ret_m in reversed(rets):
                ind = ret_m.group('indent')
                setup = (
                    f"{ind}const/4 v{norm_scratch}, 0x1{nl}"
                    f"{ind}iput v{norm_scratch}, v{norm_base}, {KSL_CLASS_DESC}->mSecurityLevelInt:I{nl}"
                )
                ibody = ibody[:ret_m.start()] + setup + ibody[ret_m.start():]
        else:
            rets = list(ret_re.finditer(ibody))
            if not rets:
                raise ValueError("KeyStoreSecurityLevel.<init>: return-void not found")
            for ret_m in reversed(rets):
                ind = ret_m.group('indent')
                setup = (
                    f"{ind}const/4 v0, 0x1{nl}"
                    f"{ind}move-object/16 v1, p0{nl}"
                    f"{ind}iput v0, v1, {KSL_CLASS_DESC}->mSecurityLevelInt:I{nl}"
                )
                ibody = ibody[:ret_m.start()] + setup + ibody[ret_m.start():]
        text = text[:init_start] + ibody + text[init_end - len(".end method"):]
        changed = True

    if _find_method_span_by_sig(text, "setSecurityLevelInt(I)V") is None:
        setter = (
            f"{nl}.method public setSecurityLevelInt(I)V{nl}"
            f"    .locals 0{nl}{nl}"
            f"    iput p1, p0, {KSL_CLASS_DESC}->mSecurityLevelInt:I{nl}"
            f"    return-void{nl}"
            f".end method{nl}"
        )
        text = text.rstrip() + nl + setter
        changed = True

    gen_span = _find_method_span_by_sig(text, KSL_GEN_SIG)
    if gen_span is None:
        raise ValueError("generateKey anchor method not found in KeyStoreSecurityLevel")
    gen_start, gen_end, gen_body = gen_span
    if KSL_MAYBE_GEN_HOOK not in gen_body:
        norm_body, base, scratch, inject_at, saved = _normalize_with_preserved(
            gen_body,
            ["obj", "obj", "obj", "obj", "int", "obj"],
            7,
            [1],
        )
        lbl = _unique_label(":cond_kaorios_ksl_gen_stock", norm_body)
        if base == 0:
            read_sec_level = f"    iget v{scratch + 6}, v0, {KSL_CLASS_DESC}->mSecurityLevelInt:I{nl}"
        else:
            read_sec_level = (
                f"    move-object/16 v0, v{base}{nl}"
                f"    iget v0, v0, {KSL_CLASS_DESC}->mSecurityLevelInt:I{nl}"
                f"    move/16 v{scratch + 6}, v0{nl}"
            )
        pre_block = (
            f"    move-object/16 v{scratch}, v{base}{nl}"
            f"    move-object/16 v{scratch + 1}, v{base + 1}{nl}"
            f"    move-object/16 v{scratch + 2}, v{base + 2}{nl}"
            f"    move-object/16 v{scratch + 3}, v{base + 3}{nl}"
            f"    move/16 v{scratch + 4}, v{base + 4}{nl}"
            f"    move-object/16 v{scratch + 5}, v{base + 5}{nl}"
            f"{read_sec_level}"
            f"    invoke-static/range {{v{scratch} .. v{scratch + 6}}}, {KSL_MAYBE_GEN_HOOK}{nl}"
            f"    move-result-object v{scratch}{nl}"
            f"    if-eqz v{scratch}, {lbl}{nl}"
            f"    return-object v{scratch}{nl}"
            f"    {lbl}{nl}"
        )
        descriptor_reg = saved[1]
        stock_part, _ = _inject_before_object_returns(
            norm_body[inject_at:],
            lambda reg, indent, line_nl: (
                f"{indent}move-object/16 v{scratch}, v{descriptor_reg}{line_nl}"
                f"{indent}move-object/16 v{scratch + 1}, {reg}{line_nl}"
                f"{indent}invoke-static/range {{v{scratch} .. v{scratch + 1}}}, {KSL_POST_GEN_HOOK}{line_nl}"
                f"{indent}move-result-object {reg}{line_nl}"
            ),
        )
        new_body = norm_body[:inject_at] + pre_block + stock_part
        text = text[:gen_start] + new_body + text[gen_end - len(".end method"):]
        changed = True

    verify_target_content("KeyStoreSecurityLevel.smali", text)
    return text, changed


KS2_PRE_GET_HOOK = (
    "Landroid/security/kaorios/KaoriosHook;->preGetKeyEntry("
    "Landroid/system/keystore2/KeyDescriptor;)Landroid/system/keystore2/KeyEntryResponse;"
)
KS2_POST_GET_HOOK = (
    "Landroid/security/kaorios/KaoriosHook;->postGetKeyEntry("
    "Landroid/system/keystore2/KeyDescriptor;"
    "Landroid/system/keystore2/KeyEntryResponse;)Landroid/system/keystore2/KeyEntryResponse;"
)
KS2_DELETE_HOOK = (
    "Landroid/security/kaorios/KaoriosHook;->deleteKeyIfVirtual("
    "Landroid/system/keystore2/KeyDescriptor;)Z"
)
KS2_GET_SIG = "getKeyEntry(Landroid/system/keystore2/KeyDescriptor;)Landroid/system/keystore2/KeyEntryResponse;"
KS2_DEL_SIG = "deleteKey(Landroid/system/keystore2/KeyDescriptor;)V"
KS2_GET_SEC_LEVEL_SIG = "getSecurityLevel(I)Landroid/security/KeyStoreSecurityLevel;"
KS2_KSL_INIT_SIG = f"{KSL_CLASS_DESC}-><init>"
KS2_LAMBDA_RE = re.compile(
    r'(?ms)^(\.method[^\r\n]*(?:lambda\$getSecurityLevel|getSecurityLevel\$lambda)[^\r\n]*\)Landroid/security/KeyStoreSecurityLevel;[ \t\r]*\r?\n.*?^[ \t]*\.end method[ \t\r]*)'
)


def patch_keystore2(content: str, update: bool = False) -> tuple[str, bool]:
    text = content
    changed = False
    nl = "\r\n" if "\r\n" in text else "\n"

    get_span = _find_method_span_by_sig(text, KS2_GET_SIG)
    if get_span is None:
        raise ValueError("getKeyEntry anchor method not found in KeyStore2")
    get_start, get_end, get_body = get_span
    if KS2_PRE_GET_HOOK not in get_body:
        norm_body, base, scratch, inject_at, saved = _normalize_with_preserved(get_body, ["obj", "obj"], 2, [1])
        lbl = _unique_label(":cond_kaorios_ks2_get_stock", norm_body)
        pre_block = (
            f"    move-object/16 v{scratch}, v{base + 1}{nl}"
            f"    invoke-static/range {{v{scratch} .. v{scratch}}}, {KS2_PRE_GET_HOOK}{nl}"
            f"    move-result-object v{scratch}{nl}"
            f"    if-eqz v{scratch}, {lbl}{nl}"
            f"    return-object v{scratch}{nl}"
            f"    {lbl}{nl}"
        )
        desc_reg = saved[1]
        stock_part, _ = _inject_before_object_returns(
            norm_body[inject_at:],
            lambda reg, indent, line_nl: (
                f"{indent}move-object/16 v{scratch}, v{desc_reg}{line_nl}"
                f"{indent}move-object/16 v{scratch + 1}, {reg}{line_nl}"
                f"{indent}invoke-static/range {{v{scratch} .. v{scratch + 1}}}, {KS2_POST_GET_HOOK}{line_nl}"
                f"{indent}move-result-object {reg}{line_nl}"
            ),
        )
        text = text[:get_start] + norm_body[:inject_at] + pre_block + stock_part + text[get_end - len(".end method"):]
        changed = True

    del_span = _find_method_span_by_sig(text, KS2_DEL_SIG)
    if del_span is not None and KS2_DELETE_HOOK not in del_span[2]:
        del_start, del_end, del_body = del_span
        norm_body, base, dscratch, inject_at, _saved = _normalize_for_scratch(del_body, ["obj", "obj"], 1)
        dlbl = _unique_label(":cond_kaorios_ks2_del_stock", norm_body)
        dblock = (
            f"    move-object/16 v{dscratch}, v{base + 1}{nl}"
            f"    invoke-static/range {{v{dscratch} .. v{dscratch}}}, {KS2_DELETE_HOOK}{nl}"
            f"    move-result v{dscratch}{nl}"
            f"    if-eqz v{dscratch}, {dlbl}{nl}"
            f"    return-void{nl}"
            f"    {dlbl}{nl}"
        )
        text = text[:del_start] + norm_body[:inject_at] + dblock + norm_body[inject_at:] + text[del_end - len(".end method"):]
        changed = True

    sec_level_span = None
    lam_match = KS2_LAMBDA_RE.search(text)
    if lam_match is not None:
        end_tok = re.sub(r'[ \t]*\.end method[ \t\r]*$', '', lam_match.group(1))
        sec_level_span = (lam_match.start(), lam_match.end(), end_tok)
    else:
        direct_span = _find_method_span_by_sig(text, KS2_GET_SEC_LEVEL_SIG)
        if direct_span is not None and "KeyStoreSecurityLevel;-><init>" in direct_span[2]:
            sec_level_span = direct_span

    if sec_level_span is not None:
        l_start, l_end, lbody = sec_level_span
        header_line = lbody.splitlines()[0]
        ptypes, sec_slot = _parse_method_param_types(header_line)
        if (
            sec_slot is not None
            and "invoke-direct" in lbody
            and "KeyStoreSecurityLevel;-><init>" in lbody
            and "setSecurityLevelInt(I)V" not in lbody
        ):
            norm_body, _base, lscratch, _inj, saved = _normalize_with_preserved(lbody, ptypes, 2, [sec_slot])
            sec_reg = saved[sec_slot]
            state = {"idx": 0, "used": norm_body}

            def _build_ksl_set(reg: str, indent: str, line_nl: str) -> str:
                idx = state["idx"]
                state["idx"] = idx + 1
                base_lbl = ":cond_kaorios_ksl_null" if idx == 0 else f":cond_kaorios_ksl_null_{idx}"
                null_lbl = _unique_label(base_lbl, state["used"])
                state["used"] += f"{line_nl}    {null_lbl}"
                return (
                    f"{indent}move-object/16 v{lscratch}, {reg}{line_nl}"
                    f"{indent}if-eqz v{lscratch}, {null_lbl}{line_nl}"
                    f"{indent}move/16 v{lscratch + 1}, v{sec_reg}{line_nl}"
                    f"{indent}invoke-virtual/range {{v{lscratch} .. v{lscratch + 1}}}, {KSL_CLASS_DESC}->setSecurityLevelInt(I)V{line_nl}"
                    f"{indent}{null_lbl}{line_nl}"
                )

            patched_l, _ = _inject_before_object_returns(norm_body, _build_ksl_set)
            text = text[:l_start] + patched_l + ".end method" + text[l_end:]
            changed = True

    verify_target_content("KeyStore2.smali", text)
    return text, changed


CPT_CALL_SIGS = (
    "call(Landroid/content/AttributionSource;Ljava/lang/String;"
    "Ljava/lang/String;Ljava/lang/String;Landroid/os/Bundle;)Landroid/os/Bundle;",
    "call(Ljava/lang/String;Ljava/lang/String;"
    "Ljava/lang/String;Ljava/lang/String;Landroid/os/Bundle;)Landroid/os/Bundle;",
)
CPT_QUERY_SIGS = (
    "query(Landroid/content/AttributionSource;Landroid/net/Uri;"
    "[Ljava/lang/String;Landroid/os/Bundle;Landroid/os/ICancellationSignal;)"
    "Landroid/database/Cursor;",
    "query(Ljava/lang/String;Landroid/net/Uri;"
    "[Ljava/lang/String;Landroid/os/Bundle;Landroid/os/ICancellationSignal;)"
    "Landroid/database/Cursor;",
)
CPT_CALL_HOOK = (
    "Landroid/security/kaorios/KaoriosHook;->maybeSpoofSettingsCall("
    "Ljava/lang/Object;Ljava/lang/String;Ljava/lang/String;Ljava/lang/String;"
    "Landroid/os/Bundle;)Landroid/os/Bundle;"
)
CPT_QUERY_HOOK = (
    "Landroid/security/kaorios/KaoriosHook;->maybeSpoofSettingsQuery("
    "Ljava/lang/Object;Landroid/net/Uri;Landroid/database/Cursor;)Landroid/database/Cursor;"
)


def patch_content_provider_transport(content: str, update: bool = False) -> tuple[str, bool]:
    text = content
    changed = False

    call_span = None
    for sig in CPT_CALL_SIGS:
        call_span = _find_method_span_by_sig(text, sig)
        if call_span is not None:
            break
    if call_span is None:
        raise ValueError("call anchor method not found in ContentProvider$Transport")
    if CPT_CALL_HOOK not in call_span[2]:
        c_start, c_end, c_body = call_span
        norm_body, _base, s, _inj, saved = _normalize_with_preserved(
            c_body, ["obj", "obj", "obj", "obj", "obj", "obj"], 5, [1, 2, 3, 4]
        )
        patched_c, _ = _inject_before_object_returns(
            norm_body,
            lambda reg, indent, nl: (
                f"{indent}move-object/16 v{s}, v{saved[1]}{nl}"
                f"{indent}move-object/16 v{s + 1}, v{saved[2]}{nl}"
                f"{indent}move-object/16 v{s + 2}, v{saved[3]}{nl}"
                f"{indent}move-object/16 v{s + 3}, v{saved[4]}{nl}"
                f"{indent}move-object/16 v{s + 4}, {reg}{nl}"
                f"{indent}invoke-static/range {{v{s} .. v{s + 4}}}, {CPT_CALL_HOOK}{nl}"
                f"{indent}move-result-object {reg}{nl}"
            ),
        )
        text = text[:c_start] + patched_c + text[c_end - len(".end method"):]
        changed = True

    query_span = None
    for sig in CPT_QUERY_SIGS:
        query_span = _find_method_span_by_sig(text, sig)
        if query_span is not None:
            break
    if query_span is not None and CPT_QUERY_HOOK not in query_span[2]:
        q_start, q_end, q_body = query_span
        norm_body, _base, s, _inj, saved = _normalize_with_preserved(
            q_body, ["obj", "obj", "obj", "obj", "obj", "obj"], 3, [1, 2]
        )
        patched_q, _ = _inject_before_object_returns(
            norm_body,
            lambda reg, indent, nl: (
                f"{indent}move-object/16 v{s}, v{saved[1]}{nl}"
                f"{indent}move-object/16 v{s + 1}, v{saved[2]}{nl}"
                f"{indent}move-object/16 v{s + 2}, {reg}{nl}"
                f"{indent}invoke-static/range {{v{s} .. v{s + 2}}}, {CPT_QUERY_HOOK}{nl}"
                f"{indent}move-result-object {reg}{nl}"
            ),
        )
        text = text[:q_start] + patched_q + text[q_end - len(".end method"):]
        changed = True

    verify_target_content("ContentProvider$Transport.smali", text)
    return text, changed


def patch_build(content: str, update: bool = False) -> tuple[str, bool]:
    fields_null = [
        "BRAND", "BRAND_FOR_ATTESTATION", "DEVICE", "DEVICE_FOR_ATTESTATION",
        "FINGERPRINT", "HARDWARE", "ID", "MANUFACTURER", "MANUFACTURER_FOR_ATTESTATION",
        "MODEL", "MODEL_FOR_ATTESTATION", "PRODUCT", "PRODUCT_FOR_ATTESTATION",
        "TAGS", "TYPE", "USER"
    ]
    anchor = fields_null[0]
    if not re.search(rf'\.field public static[^\n]*? {anchor}:Ljava/lang/String;', content):
        raise ValueError(f"Build.smali: expected field {anchor} not found — unsupported layout")
    if not re.search(r'\.field public static[^\n]*? TIME:J', content):
        raise ValueError("Build.smali: expected field TIME:J not found — unsupported layout")

    patched = content
    for f in fields_null:
        patched = re.sub(rf'(\.field public static[^\n]*?)final([^\n]*? {f}:Ljava/lang/String;)(?:[ \t]*=[^\r\n]*)?', r'\1\2 = null', patched)
        patched = re.sub(rf'(\.field public static[^\n]*? {f}:Ljava/lang/String;)[ \t]*=[^\r\n]*', r'\1 = null', patched)

    patched = re.sub(r'(\.field public static[^\n]*?)final([^\n]*? TIME:J)', r'\1\2', patched)
    return patched, (patched != content)


def patch_build_version(content: str, update: bool = False) -> tuple[str, bool]:
    fields_version = [
        "RELEASE", "RELEASE_OR_CODENAME", "RELEASE_OR_PREVIEW_DISPLAY",
        "SECURITY_PATCH", "DEVICE_INITIAL_SDK_INT"
    ]
    anchor = fields_version[0]
    if not re.search(rf'\.field public static[^\n]*? {anchor}:[^\s]+', content):
        raise ValueError(f"Build$VERSION.smali: expected field {anchor} not found — unsupported layout")

    patched = content
    for f in fields_version:
        patched = re.sub(rf'(\.field public static[^\n]*?)final([^\n]*? {f}:[^\s]+)', r'\1\2', patched)
    return patched, (patched != content)


# ==========================================
# HỆ THỐNG ĐIỀU KHIỂN & VERIFIER
# ==========================================

def get_diff_text(old_text: str, new_text: str, filename: str) -> str:
    diff = difflib.unified_diff(
        old_text.splitlines(), new_text.splitlines(),
        fromfile=f'{filename} (GỐC)', tofile=f'{filename} (ĐÃ PATCH)', lineterm=''
    )
    result = []
    has_diff = False
    for line in diff:
        has_diff = True
        if line.startswith('+') and not line.startswith('+++'): result.append(f"[THÊM] {line[1:]}")
        elif line.startswith('-') and not line.startswith('---'): result.append(f"[XÓA ] {line[1:]}")
        elif line.startswith('@@'): result.append(f"\n--- Vị trí: {line} ---")

    if has_diff:
        return f"\n[{'='*50}]\n CHI TIẾT SỬA ĐỔI FILE: {filename}\n[{'='*50}]\n" + "\n".join(result)
    return ""


def _extract_method_body(content: str, method_anchor: str, label: str) -> str:
    """Return the text of the method containing method_anchor, exclusive of .end method."""
    anchor = re.search(r'(?m)^\.method[^\n]* ' + re.escape(method_anchor) + r'[ \t]*$', content)
    start = anchor.start() if anchor else -1
    if start == -1:
        raise ValueError(f"{label}: method anchor '{method_anchor}' not found")
    end = content.find('.end method', start)
    if end == -1:
        raise ValueError(f"{label}: unterminated method at '{method_anchor}'")
    return content[start:end]


def _has_only_preamble_before(prefix: str) -> bool:
    annotation_depth = 0
    for line in re.split(r'\r?\n', prefix):
        t = line.strip()
        if annotation_depth > 0:
            if t.startswith(('.annotation ', '.subannotation ')) or t in ('.annotation', '.subannotation'):
                annotation_depth += 1
            elif t.startswith(('.end annotation', '.end subannotation')):
                annotation_depth -= 1
            continue
        if not t or t.startswith('#'):
            continue
        if t.startswith(('.annotation ', '.subannotation ')) or t in ('.annotation', '.subannotation'):
            annotation_depth += 1
        elif t.startswith((
            '.method ', '.registers ', '.locals ', '.param ', '.end param',
            '.line ', '.local ', '.end local', '.restart local', '.prologue', '.epilogue'
        )) or t == '.param':
            continue
        else:
            return False
    return annotation_depth == 0


def _verify_cpt_hooked_returns(
    method_body: str,
    method_name: str,
    hook_desc: str,
    extra_locals: int,
    preserved_count: int,
) -> None:
    directive = re.search(r'(?m)^[ \t]*\.(locals|registers)[ \t]+(\d+)[ \t\r]*$', method_body)
    if directive is None:
        raise ValueError(f"ContentProvider$Transport: {method_name} missing register directive")
    declared = int(directive.group(2))
    total_locals = declared - (6 if directive.group(1) == "registers" else 0)
    scratch = total_locals - extra_locals - preserved_count
    if scratch < 6 or total_locals > 255:
        raise ValueError(f"ContentProvider$Transport: {method_name} invalid hook register frame")
    ret_re = re.compile(r'(?m)^[ \t]*return-object[ \t]+([vp]\d+)[ \t]*(?:#[^\r\n]*)?[ \t\r]*$')
    returns = list(ret_re.finditer(method_body))
    chooks = method_body.count(hook_desc)
    if not returns or chooks != len(returns):
        raise ValueError(f"ContentProvider$Transport: incomplete {method_name} hook coverage ({chooks}/{len(returns)})")
    gap = r'(?:\r?\n[ \t]*(?:\.line\b[^\r\n]*|#[^\r\n]*)?)*\r?\n'
    save_base = scratch + extra_locals
    for ret in returns:
        reg = re.escape(ret.group(1))
        moves = gap.join(
            rf'[ \t]*move-object/16[ \t]+v{scratch + idx},[ \t]+v{save_base + idx}[ \t]*(?:#[^\r\n]*)?'
            for idx in range(preserved_count)
        )
        ret_move = rf'[ \t]*move-object/16[ \t]+v{scratch + preserved_count},[ \t]+{reg}[ \t]*(?:#[^\r\n]*)?'
        invoke = (
            rf'[ \t]*invoke-static/range[ \t]+\{{v{scratch}[ \t]*\.\.[ \t]*v{scratch + preserved_count}\}},[ \t]*'
            + re.escape(hook_desc) + r'[ \t]*(?:#[^\r\n]*)?'
        )
        res = rf'[ \t]*move-result-object[ \t]+{reg}[ \t]*(?:#[^\r\n]*)?'
        site_re = re.compile(
            rf'{moves}{gap}{ret_move}{gap}{invoke}{gap}{res}(?:\r?\n[ \t]*(?:\.line\b[^\r\n]*|#[^\r\n]*)?)*\Z'
        )
        if not site_re.search(method_body[:ret.start()]):
            raise ValueError(
                f"ContentProvider$Transport: {method_name} hook must directly feed return-object {ret.group(1)}"
            )


def verify_target_content(filename: str, content: str) -> None:
    """Run dedicated verification on smali content after patch or when already patched."""
    if filename == "ActivityThread.smali":
        if mod_at is not None:
            mod_at.verify(content)
    elif filename == "ComputerEngine.smali":
        if mod_ce is not None:
            mod_ce.verify(content)
    elif filename == "SystemServer.smali":
        if mod_ss is not None:
            mod_ss.verify(content)
    elif filename == "AppsFilterBase.smali":
        if mod_af is not None:
            mod_af.verify(content)
    elif filename == "AccessibilityManagerService.smali":
        if mod_a11y is not None:
            mod_a11y.verify(content)
    elif filename == "AndroidKeyStoreKeyPairGeneratorSpi.smali":
        body = _extract_method_body(
            content,
            "generateKeyPair()Ljava/security/KeyPair;",
            "AndroidKeyStoreKeyPairGeneratorSpi"
        )
        count = len(re.findall(r'KaoriosHook;->initGenerateSoftwareKeyPair', body))
        if count != 1:
            raise ValueError(
                f"AndroidKeyStoreKeyPairGeneratorSpi: expected exactly 1 initGenerateSoftwareKeyPair hook in generateKeyPair, found {count}"
            )
        directive = re.search(r'\.(registers|locals)\s+(\d+)', body)
        if directive is None:
            raise ValueError("generateKeyPair register directive not found")
        registers = int(directive[2]) + (1 if directive[1] == 'locals' else 0)
        _verify_register_encoding(body, registers, 1)
        entry = _generator_entry_offset(body, directive.end())
        sequence = re.match(
            r'\s*invoke-static(?P<range>/range)?\s*\{p0(?:(?(range)\s*\.\.\s*p0))?\},\s*'
            r'Landroid/security/kaorios/KaoriosHook;->initGenerateSoftwareKeyPair\(Ljava/lang/Object;\)Ljava/security/KeyPair;\s+'
            r'move-result-object\s+(?P<scratch>v\d+)\s+'
            r'if-eqz\s+(?P=scratch),\s*(?P<label>:[\w$]+)\s+'
            r'return-object\s+(?P=scratch)\s*'
            r'(?:\.(?:line|local|end local|restart local)[^\n]*\n|\s)*'
            r'(?P=label)\s*', body[entry:]
        )
        if sequence is None or int(sequence['scratch'][1:]) != registers - 2:
            raise ValueError('generateKeyPair hook must be at entry with a dedicated local and stock fallback')
        label = sequence['label']
        if len(re.findall(rf'(?m)^\s*{re.escape(label)}\s*$', body)) != 1:
            raise ValueError('generateKeyPair stock fallback label is not unique')
        stock_lines = body[entry + sequence.end():].splitlines()
        if not any(re.match(r'^\s*(?:return-object|throw)\b', line) for line in stock_lines):
            raise ValueError('unsupported generateKeyPair stock fallback: no exit')
    elif filename == "AndroidKeyStoreSpi.smali":
        body = _extract_method_body(
            content,
            "engineGetCertificateChain(Ljava/lang/String;)[Ljava/security/cert/Certificate;",
            "AndroidKeyStoreSpi"
        )
        returns = re.findall(r'(?m)^[ \t]*return-object[ \t]+([vp]\d+)[ \t]*(?:#[^\r\n]*)?[ \t\r]*$', body)
        return_count = len(returns)
        hook_count = len(re.findall(r'KaoriosHook;->CertificateChainIfNeeded', body))
        if return_count == 0:
            raise ValueError("AndroidKeyStoreSpi: no return-object found in engineGetCertificateChain")
        expected_hooks = 1 if return_count == 3 else return_count
        if hook_count != expected_hooks:
            raise ValueError(
                f"AndroidKeyStoreSpi: expected {expected_hooks} CertificateChainIfNeeded hooks, found {hook_count}"
            )
        if ('Landroid/security/kaorios/KaoriosHook;->CertificateChainIfNeeded'
                '([Ljava/security/cert/Certificate;)[Ljava/security/cert/Certificate;') in body:
            raise ValueError("AndroidKeyStoreSpi: legacy one-argument chain hook must be updated")
        debug_gap = r'(?:\s*\.(?:line|local|end local|restart local)[^\r\n]*\r?\n|\s*\r?\n)*\s*'
        three_arg = (
            "Landroid/security/kaorios/KaoriosHook;->CertificateChainIfNeeded"
            "(Ljava/lang/Object;Ljava/lang/String;[Ljava/security/cert/Certificate;)"
            "[Ljava/security/cert/Certificate;"
        )
        pairs = list(re.finditer(
            r'aput-object\s+[vp]\d+,\s*(?P<array>[vp]\d+),\s*[vp]\d+'
            + debug_gap
            + r'invoke-static\s*\{p0, p1, (?P=array)\},\s*'
            + re.escape(three_arg)
            + debug_gap + r'move-result-object\s+(?P=array)'
            + debug_gap + r'return-object\s+(?P=array)', body
        ))
        ryu_target = (
            "Landroid/security/keystore2/AndroidKeyStoreSpi;->projectryu$stock$engineGetCertificateChain"
            "(Ljava/lang/String;)[Ljava/security/cert/Certificate;"
        )
        trampoline_pairs = list(re.finditer(
            r'invoke-direct(?:/range)?\s*\{[^}]*\}\s*,\s*'
            + re.escape(ryu_target)
            + debug_gap + r'move-result-object\s+(?P<array>[vp]\d+)'
            + debug_gap + r'invoke-static\s*\{p0, p1, (?P=array)\},\s*'
            + re.escape(three_arg)
            + debug_gap + r'move-result-object\s+(?P=array)'
            + debug_gap + r'return-object\s+(?P=array)', body
        ))
        matched_coexist = (not pairs and len(trampoline_pairs) == 1 and hook_count == 1 and return_count == 1)
        if len(pairs) != hook_count and not matched_coexist:
            raise ValueError("AndroidKeyStoreSpi: dataflow mismatch; hook must directly dominate its return")
        if return_count == 3 and not matched_coexist:
            null_reg = returns[0]
            if returns != [null_reg, pairs[0].group('array'), null_reg] or not re.search(
                rf'const/4\s+{null_reg},\s*0x0\b', body[:pairs[0].start()]
            ):
                raise ValueError("AndroidKeyStoreSpi: unsupported null-return layout")
        elif return_count != hook_count:
            raise ValueError("AndroidKeyStoreSpi: unsupported return layout")
        leaf_body = _extract_method_body(
            content, "engineGetCertificate(Ljava/lang/String;)Ljava/security/cert/Certificate;",
            "AndroidKeyStoreSpi")
        leaf_body = re.sub(r'(?m)^[ \t]*\.(?:line|local|end local|restart local|param)[^\n]*\n', '', leaf_body)
        if not re.search(
            r'invoke-virtual/range \{p0 \.\. p1\}, Landroid/security/keystore2/AndroidKeyStoreSpi;->engineGetCertificateChain'
            r'\(Ljava/lang/String;\)\[Ljava/security/cert/Certificate;\s+'
            r'move-result-object v0\s+if-eqz v0, (?P<label>:[\w]+)\s+'
            r'array-length v1, v0\s+if-eqz v1, (?P=label)\s+'
            r'const/4 v1, 0x0\s+aget-object v0, v0, v1\s+return-object v0\s+(?P=label)', leaf_body):
            raise ValueError("AndroidKeyStoreSpi: single certificate must delegate to the chain with stock fallback")
    elif filename == "Instrumentation.smali":
        m1_sig = "newApplication(Ljava/lang/Class;Landroid/content/Context;)Landroid/app/Application;"
        m2_sig = "newApplication(Ljava/lang/ClassLoader;Ljava/lang/String;Landroid/content/Context;)Landroid/app/Application;"
        body1 = _extract_method_body(content, m1_sig, "Instrumentation")
        body2 = _extract_method_body(content, m2_sig, "Instrumentation")
        returns1 = len(INSTRUMENTATION_RETURN_RE.findall(body1))
        returns2 = len(INSTRUMENTATION_RETURN_RE.findall(body2))
        hooks1 = len(INSTRUMENTATION_HOOK_RE.findall(body1))
        hooks2 = len(INSTRUMENTATION_HOOK_RE.findall(body2))
        if returns1 > 0 and hooks1 != returns1:
            raise ValueError(
                f"Instrumentation: newApplication(Class,Context) expected {returns1} initContext hooks, found {hooks1}"
            )
        if returns2 > 0 and hooks2 != returns2:
            raise ValueError(
                f"Instrumentation: newApplication(ClassLoader,String,Context) expected {returns2} initContext hooks, found {hooks2}"
            )
        if hooks1 == 0 and hooks2 == 0:
            raise ValueError("Instrumentation: KaoriosHook initContext hook not found in either newApplication method")
        class_header = body1.splitlines()[0]
        class_context = 'p1' if re.search(r'\bstatic\b', class_header) else 'p2'
        for body, context_param in ((body1, class_context), (body2, 'p3')):
            allowed = _instr_allowed_context_regs(body, context_param)
            if not allowed:
                raise ValueError(
                    f"Instrumentation: Context parameter {context_param} was overwritten without an entry snapshot"
                )
            reg_alt = "|".join(re.escape(r) for r in sorted(allowed))
            for ret in INSTRUMENTATION_RETURN_RE.finditer(body):
                preceding = body[:ret.start()]
                hook = re.search(
                    rf'(?m)^[ \t]*invoke-static(?:/range)?\s*\{{(?:{reg_alt})(?:\s*\.\.\s*(?:{reg_alt}))?\}},\s*'
                    r'Landroid/security/kaorios/KaoriosHook;->initContext\(Landroid/content/Context;\)V[ \t]*(?:#[^\r\n]*)?[ \t\r]*\s*\Z',
                    preceding
                )
                if hook is None:
                    raise ValueError(
                        f"Instrumentation: initContext must directly dominate each return with the preserved Context register ({sorted(allowed)})"
                    )
    elif filename == "ApplicationPackageManager.smali":
        pat = re.search(r'(\.method[^\r\n]*?hasSystemFeature\(Ljava/lang/String;I\)Z.*?^[ \t]*\.end method[ \t\r]*)', content, flags=re.DOTALL | re.MULTILINE)
        if pat is None:
            raise ValueError("ApplicationPackageManager: hasSystemFeature(Ljava/lang/String;I)Z method not found")
        body = pat.group(1)
        directive = re.search(r'\.(registers|locals)\s+(\d+)', body)
        if directive is None:
            raise ValueError("hasSystemFeature register directive not found")
        registers = int(directive[2]) + (3 if directive[1] == 'locals' else 0)
        _verify_register_encoding(body, registers, 3)
        sequence = re.search(
            r'invoke-static(?:/range)?\s*\{p1(?:,\s*p2|\s*\.\.\s*p2)\},\s*'
            r'Landroid/security/kaorios/KaoriosHook;->hasSystemFeature\(Ljava/lang/String;I\)Ljava/lang/Boolean;\s+'
            r'move-result-object\s+(?P<scratch>v\d+)\s+'
            r'if-eqz\s+(?P=scratch),\s*(?P<label>:[\w$]+)\s+'
            r'invoke-virtual(?:/range)?\s*\{(?P=scratch)(?:\s*\.\.\s*(?P=scratch))?\},\s*'
            r'Ljava/lang/Boolean;->booleanValue\(\)Z\s+'
            r'move-result\s+(?P=scratch)\s+'
            r'return\s+(?P=scratch)\s+'
            r'(?:\.line\s+\d+\s+)*'
            r'(?P=label)\b', body
        )
        if sequence is None or body.count('KaoriosHook;->hasSystemFeature') != 1:
            raise ValueError("ApplicationPackageManager: invalid hasSystemFeature hook control flow")
        if len(re.findall(rf'(?m)^\s*{re.escape(sequence.group("label"))}[ \t\r]*$', body)) != 1:
            raise ValueError("ApplicationPackageManager: stock branch target is not unique")
        if not _has_only_preamble_before(body[:sequence.start()]):
            raise ValueError("ApplicationPackageManager: hook is after stock logic")
        for sig, hook_desc, name in (
            (APM_INSTALLER_PKG_SIG, APM_INSTALLER_PKG_HOOK, "getInstallerPackageName"),
            (APM_INSTALL_SOURCE_INFO_SIG, APM_INSTALL_SOURCE_INFO_HOOK, "getInstallSourceInfo"),
        ):
            span = _find_method_span_by_sig(content, sig)
            if span is None:
                continue
            mbody = span[2]
            ret_re = re.compile(r'(?m)^[ \t]*return-object[ \t]+([vp]\d+)[ \t]*(?:#[^\r\n]*)?[ \t\r]*$')
            returns = list(ret_re.finditer(mbody))
            hook_cnt = mbody.count(hook_desc)
            if not returns or hook_cnt != len(returns):
                raise ValueError(f"ApplicationPackageManager: {name} incomplete hook coverage")
            expected_range_size = 1 if hook_desc == APM_INSTALLER_PKG_HOOK else 2
            gap = r'(?:\r?\n[ \t]*(?:\.line\b[^\r\n]*|#[^\r\n]*)?)*\r?\n'
            for ret in returns:
                reg = re.escape(ret.group(1))
                preceding = mbody[:ret.start()]
                site = re.search(
                    r'invoke-static/range\s*\{v(\d+)\s*\.\.\s*v(\d+)\},\s*'
                    + re.escape(hook_desc) + gap
                    + rf'[ \t]*move-result-object[ \t]+{reg}[ \t]*(?:#[^\r\n]*)?'
                    + r'(?:\r?\n[ \t]*(?:\.line\b[^\r\n]*|#[^\r\n]*)?)*\Z',
                    preceding,
                )
                if site is None:
                    raise ValueError(
                        f"ApplicationPackageManager: {name} hook does not directly feed return-object {ret.group(1)}"
                    )
                if int(site.group(2)) - int(site.group(1)) != expected_range_size:
                    raise ValueError(f"ApplicationPackageManager: {name} invalid invoke-static/range arity")
    elif filename == 'Settings$NameValueCache.smali':
        body, _, _, entry = _name_value_entry(content)
        if _NV_LEGACY_HOOK_RE.search(body):
            raise ValueError(
                'NameValueCache: legacy boolean hook ABI; restore Settings$NameValueCache '
                'from the matching stock ROM before applying the current String hook; '
                '--update preserves this input'
            )
        sequence = re.match(
            _NV_ENTRY_WS_OR_META + r'invoke-static/range \{p1 \.\. p3\}, ' + re.escape(NAME_VALUE_HOOK)
            + _NV_WS_OR_META + r'move-result-object v0'
            + _NV_WS_OR_META + r'if-eqz v0, (?P<label>:[\w$]+)'
            + _NV_WS_OR_META + r'return-object v0'
            + _NV_WS_OR_META + r'(?P=label)[ \t\r]*(?:\r?\n|$)',
            body[entry:],
        )
        if sequence is None or body.count('KaoriosHook;') != 1:
            raise ValueError('NameValueCache: invalid entry hook or incomplete hook coverage')
        label = sequence['label']
        if len(re.findall(rf'(?m)^[ \t]*{re.escape(label)}[ \t\r]*$', body)) != 1:
            raise ValueError('NameValueCache: stock fallback label is not unique')
        stock = body[entry + sequence.end():]
        if not re.search(r'(?m)^[ \t]*(?:return-object|throw)\b', stock):
            raise ValueError('unsupported NameValueCache stock fallback: no exit')
    elif filename == "KeyStoreSecurityLevel.smali":
        if not re.search(r'(?m)^\.field\b[^\r\n]*\bmSecurityLevelInt:I\b[ \t\r]*$', content):
            raise ValueError("KeyStoreSecurityLevel: missing mSecurityLevelInt:I field declaration")
        init_span = _find_method_span_by_sig(content, KSL_INIT_SIG)
        if init_span is None:
            raise ValueError("KeyStoreSecurityLevel: missing <init> method")
        init_body = init_span[2]
        init_rets = list(re.finditer(r'(?m)^[ \t]*return-void\b[ \t]*(?:#[^\r\n]*)?[ \t\r]*$', init_body))
        init_iput_re = re.compile(
            r'(?m)^[ \t]*iput\s+[vp]\d+,\s*[vp]\d+,\s*'
            + re.escape(f"{KSL_CLASS_DESC}->mSecurityLevelInt:I") + r'[ \t]*(?:#[^\r\n]*)?[ \t\r]*$'
        )
        if not init_rets or len(init_iput_re.findall(init_body)) < len(init_rets):
            raise ValueError("KeyStoreSecurityLevel: <init> must initialize mSecurityLevelInt:I before every return-void")
        before_ret_re = re.compile(
            r'(?m)^[ \t]*iput\s+[vp]\d+,\s*[vp]\d+,\s*'
            + re.escape(f"{KSL_CLASS_DESC}->mSecurityLevelInt:I")
            + r'[ \t]*(?:#[^\r\n]*)?(?:\r?\n[ \t]*(?:\.line\b[^\r\n]*|#[^\r\n]*)?)*\Z'
        )
        for ret in init_rets:
            if not before_ret_re.search(init_body[:ret.start()]):
                raise ValueError("KeyStoreSecurityLevel: <init> return-void not preceded by mSecurityLevelInt:I initialization")
        setter_span = _find_method_span_by_sig(content, "setSecurityLevelInt(I)V")
        if setter_span is None:
            raise ValueError("KeyStoreSecurityLevel: missing setSecurityLevelInt(I)V setter")
        setter_iput_re = re.compile(
            r'(?m)^[ \t]*iput\s+p1,\s*p0,\s*'
            + re.escape(f"{KSL_CLASS_DESC}->mSecurityLevelInt:I") + r'[ \t]*(?:#[^\r\n]*)?[ \t\r]*$'
        )
        if not (setter_iput_re.search(setter_span[2]) and re.search(r'(?m)^[ \t]*return-void\b', setter_span[2])):
            raise ValueError("KeyStoreSecurityLevel: setSecurityLevelInt(I)V must write p1 to p0.mSecurityLevelInt:I and return")
        gspan = _find_method_span_by_sig(content, KSL_GEN_SIG)
        if gspan is None or gspan[2].count(KSL_MAYBE_GEN_HOOK) != 1:
            raise ValueError("KeyStoreSecurityLevel: generateKey missing maybeGenerateKey pre-hook")
        stock_tail = gspan[2][gspan[2].index(KSL_MAYBE_GEN_HOOK):]
        ret_cnt = len(re.findall(r'(?m)^[ \t]*return-object\b', stock_tail))
        post_cnt = stock_tail.count(KSL_POST_GEN_HOOK)
        if ret_cnt < 1 or post_cnt != ret_cnt - 1:
            raise ValueError("KeyStoreSecurityLevel: generateKey missing postGenerateKey hook")
    elif filename == "KeyStore2.smali":
        gspan = _find_method_span_by_sig(content, KS2_GET_SIG)
        if gspan is None or gspan[2].count(KS2_PRE_GET_HOOK) != 1:
            raise ValueError("KeyStore2: getKeyEntry missing preGetKeyEntry hook")
        tail = gspan[2][gspan[2].index(KS2_PRE_GET_HOOK):]
        ret_cnt = len(re.findall(r'(?m)^[ \t]*return-object\b', tail))
        post_cnt = tail.count(KS2_POST_GET_HOOK)
        if ret_cnt < 1 or post_cnt != ret_cnt - 1:
            raise ValueError("KeyStore2: getKeyEntry missing postGetKeyEntry hook")
        del_span = _find_method_span_by_sig(content, KS2_DEL_SIG)
        if del_span is not None and del_span[2].count(KS2_DELETE_HOOK) != 1:
            raise ValueError("KeyStore2: deleteKey missing deleteKeyIfVirtual hook")
        sec_level_text = None
        lam = KS2_LAMBDA_RE.search(content)
        if lam is not None and "KeyStoreSecurityLevel;-><init>" in lam.group(1):
            sec_level_text = lam.group(1)
        else:
            direct = _find_method_span_by_sig(content, KS2_GET_SEC_LEVEL_SIG)
            if direct is not None and "KeyStoreSecurityLevel;-><init>" in direct[2]:
                sec_level_text = direct[2]
        if sec_level_text is not None:
            header_line = sec_level_text.splitlines()[0]
            _, sec_slot = _parse_method_param_types(header_line)
            if sec_slot is not None:
                l_ret_cnt = len(re.findall(r'(?m)^[ \t]*return-object\b', sec_level_text))
                set_sec_cnt = sec_level_text.count("setSecurityLevelInt(I)V")
                if l_ret_cnt < 1 or set_sec_cnt != l_ret_cnt:
                    raise ValueError(
                        f"KeyStore2: securityLevel factory missing setSecurityLevelInt(I)V call on all returns ({set_sec_cnt}/{l_ret_cnt})"
                    )
                labels = re.findall(r'(?m)^[ \t]*(:[A-Za-z0-9_$]+)[ \t\r]*$', sec_level_text)
                if len(labels) != len(set(labels)):
                    raise ValueError("KeyStore2: securityLevel factory contains duplicate labels")
        else:
            code_only = "\n".join(_strip_data(line) for line in content.splitlines())
            if KS2_KSL_INIT_SIG in code_only and "setSecurityLevelInt(I)V" not in code_only:
                raise ValueError(
                    "KeyStore2: constructs KeyStoreSecurityLevel without wiring setSecurityLevelInt(I)V (unsupported getSecurityLevel/lambda layout)"
                )
    elif filename == "ContentProvider$Transport.smali":
        cspan = None
        for sig in CPT_CALL_SIGS:
            cspan = _find_method_span_by_sig(content, sig)
            if cspan is not None:
                break
        if cspan is None:
            raise ValueError("ContentProvider$Transport: call method not found")
        _verify_cpt_hooked_returns(cspan[2], "call", CPT_CALL_HOOK, extra_locals=5, preserved_count=4)
        qspan = None
        for sig in CPT_QUERY_SIGS:
            qspan = _find_method_span_by_sig(content, sig)
            if qspan is not None:
                break
        if qspan is not None:
            _verify_cpt_hooked_returns(qspan[2], "query", CPT_QUERY_HOOK, extra_locals=3, preserved_count=2)
    elif filename == "Build.smali":
        fields_null = [
            "BRAND", "BRAND_FOR_ATTESTATION", "DEVICE", "DEVICE_FOR_ATTESTATION",
            "FINGERPRINT", "HARDWARE", "ID", "MANUFACTURER", "MANUFACTURER_FOR_ATTESTATION",
            "MODEL", "MODEL_FOR_ATTESTATION", "PRODUCT", "PRODUCT_FOR_ATTESTATION",
            "TAGS", "TYPE", "USER"
        ]
        for f in fields_null:
            m = re.search(rf'\.field public static[^\n]* {f}:Ljava/lang/String;', content)
            if not m:
                if f.endswith("_FOR_ATTESTATION") and not re.search(rf'\.field[^\n]* {f}:', content):
                    continue  # These fields are absent in the included Android 13 sample.
                raise ValueError(f"Build.smali post-patch: field {f} not found")
            if "final" in m.group(0):
                raise ValueError(f"Build.smali post-patch: field {f} still has 'final' modifier — patch did not apply")
            initializer = content[m.end():content.find('\n', m.end()) if '\n' in content[m.end():] else len(content)]
            if initializer.strip() not in ('', '= null'):
                raise ValueError(f"Build.smali post-patch: field {f} must have a null initializer")
        m_time = re.search(r'\.field public static[^\n]* TIME:J', content)
        if not m_time:
            raise ValueError("Build.smali post-patch: field TIME:J not found")
        if "final" in m_time.group(0):
            raise ValueError("Build.smali post-patch: field TIME:J still has 'final' modifier — patch did not apply")
    elif filename == "Build$VERSION.smali":
        fields_version = [
            "RELEASE", "RELEASE_OR_CODENAME", "RELEASE_OR_PREVIEW_DISPLAY",
            "SECURITY_PATCH", "DEVICE_INITIAL_SDK_INT"
        ]
        for f in fields_version:
            m = re.search(rf'\.field public static[^\n]* {f}:[^\s]+', content)
            if not m:
                raise ValueError(f"Build$VERSION.smali post-patch: field {f} not found")
            if "final" in m.group(0):
                raise ValueError(f"Build$VERSION.smali post-patch: field {f} still has 'final' modifier — patch did not apply")


def apply_target_patch(filename: str, content: str, targets: dict, update: bool = False) -> tuple[str, str, str | None]:
    """Execute patch and verification for a target. Returns (status, patched_content, error_message)."""
    patch_fn = targets.get(filename)
    if patch_fn is None:
        return PatchStatus.NOT_TARGET, content, None

    owners = {
        'ActivityThread.smali': 'Landroid/app/ActivityThread;',
        'ComputerEngine.smali': 'Lcom/android/server/pm/ComputerEngine;',
        'SystemServer.smali': 'Lcom/android/server/SystemServer;',
        'AppsFilterBase.smali': 'Lcom/android/server/pm/AppsFilterBase;',
        'AccessibilityManagerService.smali': 'Lcom/android/server/accessibility/AccessibilityManagerService;',
        'AndroidKeyStoreKeyPairGeneratorSpi.smali': 'Landroid/security/keystore2/AndroidKeyStoreKeyPairGeneratorSpi;',
        'AndroidKeyStoreSpi.smali': 'Landroid/security/keystore2/AndroidKeyStoreSpi;',
        'KeyStoreSecurityLevel.smali': 'Landroid/security/KeyStoreSecurityLevel;',
        'KeyStore2.smali': 'Landroid/security/KeyStore2;',
        'ContentProvider$Transport.smali': 'Landroid/content/ContentProvider$Transport;',
        'Instrumentation.smali': 'Landroid/app/Instrumentation;',
        'ApplicationPackageManager.smali': 'Landroid/app/ApplicationPackageManager;',
        'Settings$NameValueCache.smali': 'Landroid/provider/Settings$NameValueCache;',
        'Build.smali': 'Landroid/os/Build;',
        'Build$VERSION.smali': 'Landroid/os/Build$VERSION;',
    }
    owner = owners.get(filename)
    declarations = re.findall(r'(?m)^\.class[ \t]+(?:[^\r\n]*?[ \t]+)?(L[^\s;]+;)[ \t\r]*$', content)
    if owner is None or declarations != [owner]:
        return PatchStatus.UNSUPPORTED_LAYOUT, content, f'{filename}: expected class descriptor {owner}'

    try:
        headers = re.findall(r'(?m)^\.method[^\r\n]*?[ \t]+([^\s(]+\([^\r\n]*?)[ \t\r]*$', content)
        if len(headers) != len(set(headers)):
            raise ValueError(f'{filename}: ambiguous duplicate method declaration')
        import inspect
        sig = inspect.signature(patch_fn)
        if 'update' in sig.parameters:
            patched_content, changed = patch_fn(content, update=update)
        else:
            patched_content, changed = patch_fn(content)
        # Verify the content satisfies all hook constraints
        verify_target_content(filename, patched_content)
        if changed:
            return PatchStatus.PATCHED, patched_content, None
        else:
            return PatchStatus.ALREADY_PATCHED, content, None
    except ValueError as e:
        msg = str(e)
        if any(term in msg.lower() for term in ("anchor", "not found", "ambiguous", "unterminated", "unsupported", "missing", "expected exactly one", "found 0")):
            return PatchStatus.UNSUPPORTED_LAYOUT, content, msg
        return PatchStatus.FAILED, content, msg
    except Exception as e:
        return PatchStatus.FAILED, content, str(e)


def run_directory_verifiers(root_path: Path, processed_filenames: set[str]) -> list[str]:
    """Run tree-level verifiers if target components were present in the directory."""
    errors = []
    if "ActivityThread.smali" in processed_filenames and mod_v_fw is not None:
        try:
            mod_at.verify(mod_v_fw.find_activity_thread(root_path).read_bytes().decode('utf-8'))
        except Exception as e:
            errors.append(f"Framework verifier (ActivityThread): {e}")

    if "ComputerEngine.smali" in processed_filenames and mod_v_ce is not None:
        try:
            mod_v_ce.verify_caller(root_path)
        except Exception as e:
            errors.append(f"Services verifier (ComputerEngine): {e}")

    if "SystemServer.smali" in processed_filenames and mod_v_ss is not None:
        try:
            mod_v_ss.verify_caller(root_path)
        except Exception as e:
            errors.append(f"Services verifier (SystemServer): {e}")

    return errors


def _verify_payload_calls(contents: dict[Path, str], payload_smali: str | Path) -> None:
    verifier = _load_sibling('verify-payload-abi.py', 'payload_abi')
    if verifier is None:
        raise ValueError('payload ABI verifier unavailable')
    with tempfile.TemporaryDirectory(prefix='kaorios-abi-') as directory:
        staged_root = Path(directory)
        for relative, content in contents.items():
            staged = staged_root / relative
            staged.parent.mkdir(parents=True, exist_ok=True)
            staged.write_bytes(content.encode('utf-8'))
        payload_root = Path(payload_smali)
        if payload_root.is_file():
            payload_root = payload_root.parent
        verifier.verify_calls(staged_root, payload_root)


def process_files(root_path: str | Path, mode: str, slow: bool = True, update: bool = False,
                  payload_smali: str | Path | None = None) -> bool:
    if payload_smali is None:
        print('[!] Caller-only; payload ABI not verified. Supply --payload-smali to verify compatibility.')
    targets = {}
    if mode in ['1', '3']:
        targets.update({
            "ActivityThread.smali": patch_activity_thread,
            "ComputerEngine.smali": patch_computer_engine,
            "SystemServer.smali": patch_system_server,
            "AppsFilterBase.smali": patch_apps_filter_base,
            "AccessibilityManagerService.smali": patch_accessibility_manager_service,
            "AndroidKeyStoreKeyPairGeneratorSpi.smali": patch_keystore_generator,
            "AndroidKeyStoreSpi.smali": patch_keystore_spi,
            "KeyStoreSecurityLevel.smali": patch_keystore_security_level,
            "KeyStore2.smali": patch_keystore2,
            "ContentProvider$Transport.smali": patch_content_provider_transport,
            "ApplicationPackageManager.smali": patch_app_pkg_manager,
            "Instrumentation.smali": patch_instrumentation,
            "Settings$NameValueCache.smali": patch_name_value_cache,
        })
    if mode in ['2', '3']:
        targets.update({
            "Build.smali": patch_build,
            "Build$VERSION.smali": patch_build_version
        })

    p = Path(root_path)

    if p.is_symlink():
        print('[!] Unsupported layout: symbolic-link target.')
        return False

    # Single file target
    if p.is_file():
        file = p.name
        if file not in targets:
            print(f"[-] {file} không nằm trong danh sách mục tiêu patch của mode {mode}.")
            return False

        content = p.read_bytes().decode("utf-8")
        status, patched_content, err_msg = apply_target_patch(file, content, targets, update=update)
        if payload_smali is not None and status in (PatchStatus.PATCHED, PatchStatus.ALREADY_PATCHED):
            try:
                _verify_payload_calls({Path(file): patched_content}, payload_smali)
            except ValueError as error:
                print(f'[!] Payload ABI verification failed: {error}')
                return False

        if status == PatchStatus.PATCHED:
            diff_output = get_diff_text(content, patched_content, file)
            if slow:
                slow_print(diff_output, delay=0.01)
            else:
                print(diff_output)
            p.write_bytes(patched_content.encode("utf-8"))
            print(f"    [+] ĐÃ TỰ ĐỘNG LƯU: {file} (Status: {status})\n")
            return True
        elif status == PatchStatus.ALREADY_PATCHED:
            if update:
                p.write_bytes(patched_content.encode("utf-8"))
                print(f"    [+] ĐÃ CẬP NHẬT (UPDATE): {file} (Verifier PASS).\n")
            else:
                print(f"    [=] {file}: ĐÃ ĐƯỢC PATCH TỪ TRƯỚC (Verifier PASS).\n")
            return True
        elif status == PatchStatus.UNSUPPORTED_LAYOUT:
            print(f"    [!] {file}: BỐ CỤC KHÔNG HỖ TRỢ (UNSUPPORTED LAYOUT): {err_msg}\n")
            return False
        else:
            print(f"    [!] {file}: THẤT BẠI (FAILED): {err_msg}\n")
            return False

    if not p.is_dir():
        print(f"[!] Đường dẫn không tồn tại: {p.resolve()}")
        return False

    print(f"\n[*] Đang quét tự động tại thư mục: {p.resolve()} ...")
    if slow:
        time.sleep(0.3)

    candidates = sorted(path for path in p.rglob('*.smali') if path.name in targets)
    names = [path.name for path in candidates]
    if len(names) != len(set(names)):
        print('[!] Unsupported layout: ambiguous duplicate target filenames.')
        return False
    if any(path.is_symlink() for path in candidates):
        print('[!] Unsupported layout: symbolic-link target.')
        return False

    # Validate all content and tree-level target locations before touching originals.
    planned = {}
    with tempfile.TemporaryDirectory(prefix='kaorios-preflight-') as directory:
        staged_root = Path(directory)
        for path in candidates:
            content = path.read_bytes().decode('utf-8')
            result = apply_target_patch(path.name, content, targets, update=update)
            status, patched_content, error = result
            if status not in (PatchStatus.PATCHED, PatchStatus.ALREADY_PATCHED):
                print(f'[!] {path.name}: {status}: {error}')
                return False
            planned[path] = (content, result)
            staged = staged_root / path.relative_to(p)
            staged.parent.mkdir(parents=True, exist_ok=True)
            staged.write_bytes(patched_content.encode('utf-8'))
        if payload_smali is not None:
            verifier = _load_sibling('verify-payload-abi.py', 'payload_abi')
            try:
                if verifier is None:
                    raise ValueError('payload ABI verifier unavailable')
                verifier.verify_calls(staged_root, Path(payload_smali))
            except ValueError as error:
                print(f'[!] Payload ABI verification failed: {error}')
                return False
        tree_errors = run_directory_verifiers(staged_root, set(names))
        if tree_errors:
            for error in tree_errors:
                print(f'[!] {error}')
            return False
    # Also reject concurrent changes between preflight and publication.
    if any(path.read_bytes() != content.encode('utf-8') for path, (content, _) in planned.items()):
        print('[!] Target changed during preflight; no files written.')
        return False

    processed_targets: set[str] = set()
    patched_count = 0
    already_patched_count = 0
    updated_count = 0
    unsupported_count = 0
    failed_count = 0

    for filepath, (content, (status, patched_content, err_msg)) in planned.items():
        file = filepath.name
        processed_targets.add(file)
        if status == PatchStatus.PATCHED:
            diff_output = get_diff_text(content, patched_content, file)
            if slow:
                slow_print(diff_output, delay=0.01)
            else:
                print(diff_output)
            filepath.write_bytes(patched_content.encode("utf-8"))
            print(f"    [+] ĐÃ TỰ ĐỘNG LƯU: {file} (Status: {status})\n")
            patched_count += 1
            if slow:
                time.sleep(0.1)
        elif status == PatchStatus.ALREADY_PATCHED:
            if update:
                filepath.write_bytes(patched_content.encode("utf-8"))
                print(f"    [+] ĐÃ CẬP NHẬT (UPDATE): {file} (Verifier PASS).\n")
                updated_count += 1
            else:
                print(f"    [=] {file}: ĐÃ ĐƯỢC PATCH TỪ TRƯỚC (Verifier PASS).\n")
                already_patched_count += 1

    total_processed = patched_count + already_patched_count + updated_count + unsupported_count + failed_count
    if total_processed == 0:
        print("[-] Không tìm thấy file mục tiêu nào trong thư mục.")
        return False

    # If any target encountered error or unsupported layout, fail closed
    if failed_count > 0 or unsupported_count > 0:
        print(f"\n[!] THẤT BẠI: Có {failed_count + unsupported_count} file gặp lỗi / unsupported layout.")
        return False

    summary_details = f"{patched_count} đã patch"
    if updated_count > 0:
        summary_details += f", {updated_count} đã cập nhật"
    if already_patched_count > 0:
        summary_details += f", {already_patched_count} đã patch từ trước"
    print(f"\n[+] HOÀN TẤT: Đã xử lý {total_processed} file mục tiêu ({summary_details}). Tất cả verifier đều PASS.")
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Kaorios Android 12-17 Auto-Patcher")
    parser.add_argument("path", nargs="?", default=None, help="Directory or smali file to patch")
    parser.add_argument("--mode", choices=["1", "2", "3"], default=None, help="1=Hooks (A12-A17), 2=Build Spoof (A17 only), 3=Hooks + Build Spoof (A17 only)")
    parser.add_argument("--android-version", choices=["12", "13", "14", "15", "16", "17"], default=None,
                        help="Target Android generation. Required for documented usage; mode 2/3 only support 17.")
    parser.add_argument("--update", "-u", action="store_true", help="Update and rewrite targets even if already patched (Verifier PASS)")
    parser.add_argument("--no-delay", action="store_true", help="Disable output animation delays")
    parser.add_argument("--payload-smali", type=Path, help="Disassembled payload to verify facade ABI before writing")
    args = parser.parse_args()

    # Non-interactive CLI mode. Keep omitted --android-version compatible with
    # older automation, but documented invocations must pass it explicitly.
    if args.path is not None and args.mode is not None:
        if args.android_version is not None and args.mode in ("2", "3") and args.android_version != "17":
            parser.error("mode 2/3 contains the Android 17-only Build spoof; use mode 1 on Android 12-16")
        if args.android_version is None:
            print("[!] --android-version not supplied; using layout detection only (legacy compatibility).")
        else:
            print(f"[*] Target Android {args.android_version}; hooks remain verifier/layout driven.")
        success = process_files(args.path, args.mode, slow=not args.no_delay, update=args.update,
                                payload_smali=args.payload_smali)
        sys.exit(0 if success else 1)

    # Interactive mode
    print("========================================")
    print("   KAORIOS PATCHER — ANDROID 12 → 17")
    print("========================================")
    print("  [1]. Patch Kaorios Hooks (Android 12-17; layout verified)")
    print("  [2]. Patch Build Spoof (Android 17 only)")
    print("  [3]. Hooks + Build Spoof (Android 17 only)")

    try:
        android_version = args.android_version
        if android_version is None:
            android_version = input("\n-> Android version (12/13/14/15/16/17): ").strip()
        if android_version not in ("12", "13", "14", "15", "16", "17"):
            print("Android version không hợp lệ!")
            sys.exit(1)

        mode = args.mode
        if mode is None:
            mode = input("-> Nhập lựa chọn (1/2/3): ").strip()
        if mode not in ['1', '2', '3']:
            print("Lựa chọn không hợp lệ!")
            sys.exit(1)
        if mode in ("2", "3") and android_version != "17":
            print("Mode 2/3 có Build spoof riêng Android 17. Android 12-16 dùng mode 1.")
            sys.exit(1)

        update = args.update
        if not update:
            update_choice = input("-> Cho phép update/ghi đè nếu đã patch từ trước? (y/N): ").strip().lower()
            update = update_choice in ("y", "yes")

        target_dir = args.path
        if target_dir is None:
            target_dir = input("-> Nhập đường dẫn thư mục smali (nhấn Enter để dùng thư mục hiện tại): ").strip()
            if not target_dir:
                target_dir = str(SCRIPT_DIR)

        success = process_files(target_dir, mode, slow=not args.no_delay, update=update,
                                payload_smali=args.payload_smali)
        if not success:
            sys.exit(1)
    except Exception as e:
        print(f"\n[!] LỖI TOOL: {e}")
        sys.exit(1)

    print("\n" + "="*40)
    if sys.stdin.isatty():
        input(">>> NHẤN ENTER ĐỂ TẮT TOOL <<<")


if __name__ == "__main__":
    main()
