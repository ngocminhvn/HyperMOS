#!/usr/bin/env python3
"""Fail-closed AccessibilityManagerService smali patcher for Kaorios v2.0.6.4."""
from __future__ import annotations

import argparse
import importlib.util
import re
from pathlib import Path

STATE_HOOK = "Landroid/security/kaorios/KaoriosHook;->maybeSpoofAccessibilityState(IJ)J"
HIDE_HOOK = "Landroid/security/kaorios/KaoriosHook;->shouldHideAccessibilityForUid(I)Z"

ADD_CLIENT_SIG = "addClient(Landroid/view/accessibility/IAccessibilityManagerClient;I)J"
ENABLED_LIST_SIG = "getEnabledAccessibilityServiceList(II)Ljava/util/List;"
INSTALLED_LIST_PARCELED_SIG = "getInstalledAccessibilityServiceList(I)Landroid/content/pm/ParceledListSlice;"
INSTALLED_LIST_LIST_SIG = "getInstalledAccessibilityServiceList(I)Ljava/util/List;"
ADD_CLIENT_RET_LABEL = ":kaorios_addclient_ret"

CLASS_RE = re.compile(
    r"(?m)^[ \t]*\.class\b[^\r\n]*Lcom/android/server/accessibility/AccessibilityManagerService;[ \t\r]*$"
)
METHOD_END_RE = re.compile(r"(?m)^[ \t]*\.end method[ \t\r]*(?:\r?\n|$)")
LABEL_LINE_RE = re.compile(r"(?m)^[ \t]*(:[A-Za-z0-9_$.-]+)[ \t]*(?:#[^\r\n]*)?[ \t]*(?=\r?$)")
CATCH_RANGE_RE = re.compile(
    r"(?m)^[ \t]*\.(?:catch|catchall)\b[^\r\n]*\{\s*(:[A-Za-z0-9_$.-]+)\s*\.\.\s*(:[A-Za-z0-9_$.-]+)\s*\}"
)
RETURN_WIDE_RE = re.compile(
    r"(?m)^(?P<indent>[ \t]*)return-wide[ \t]+(?P<reg>[vp]\d+)[ \t]*(?:#[^\r\n]*)?[ \t]*(?=\r?$)"
)
STATE_HOOK_LINE_RE = re.compile(
    r"(?m)^[ \t]*invoke-static/range\s*\{[^}]*\},\s*"
    + re.escape(STATE_HOOK)
    + r"[ \t]*(?:#[^\r\n]*)?[ \t]*(?=\r?$)"
)
_INS_GAP = r"(?:\r?\n[ \t]*(?:\.(?:line|local|end local|restart local)\b[^\r\n]*|#[^\r\n]*)?)*\r?\n"
_TRAILING_META = r"(?:\r?\n[ \t]*(?:\.(?:line|local|end local|restart local)\b[^\r\n]*|#[^\r\n]*)?)*"
_WS_OR_META = r"(?:\s|(?:(?:#|\.(?:line|local|end local|restart local)\b)[^\r\n]*))+"
LEGACY_HOOK_RETURN_RE = re.compile(
    r"(?m)^(?P<indent>[ \t]*)(?P<binder>invoke-static\s*\{\},\s*Landroid/os/Binder;->getCallingUid\(\)I)[ \t]*(?:#[^\r\n]*)?" + _INS_GAP
    + r"[ \t]*move-result\s+(?P<uidReg>[vp]\d+)[ \t]*(?:#[^\r\n]*)?"
    + r"(?:" + _INS_GAP + r"[ \t]*move-wide(?:/16|/from16)?\s+(?P<wideDst>[vp]\d+),\s*(?P<wideSrc>[vp]\d+)[ \t]*(?:#[^\r\n]*)?)?" + _INS_GAP
    + r"[ \t]*(?P<hook>invoke-static/range\s*\{(?P<rStart>[vp]\d+)\s*\.\.\s*(?P<rEnd>[vp]\d+)\},\s*"
    + re.escape(STATE_HOOK) + r")[ \t]*(?:#[^\r\n]*)?" + _INS_GAP
    + r"[ \t]*move-result-wide\s+(?P<resReg>[vp]\d+)[ \t]*(?:#[^\r\n]*)?" + _INS_GAP
    + r"[ \t]*return-wide\s+(?P<retReg>[vp]\d+)[ \t]*(?:#[^\r\n]*)?[ \t]*(?=\r?$)"
)


def _load_ops():
    path = Path(__file__).with_name("kaorios_patcher.py")
    spec = importlib.util.spec_from_file_location("kaorios_patcher_ops", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _method_span(text: str, sig: str) -> tuple[int, int] | None:
    m = re.search(rf"(?m)^\.method[^\r\n]*[ \t]{re.escape(sig)}[ \t\r]*(?:\r?\n|$)", text)
    if m is None:
        return None
    end = METHOD_END_RE.search(text, m.end())
    if end is None:
        raise ValueError(f"unterminated method: {sig}")
    return m.start(), end.end()


def _try_ranges(body: str) -> list[tuple[int, int]]:
    label_positions: dict[str, list[int]] = {}
    for m in LABEL_LINE_RE.finditer(body):
        label_positions.setdefault(m.group(1), []).append(m.start())
    ranges: list[tuple[int, int]] = []
    for m in CATCH_RANGE_RE.finditer(body):
        start_lbl, end_lbl = m.group(1), m.group(2)
        starts = label_positions.get(start_lbl, [])
        if len(starts) != 1:
            raise ValueError(f"AccessibilityManagerService.addClient: missing or duplicate try label {start_lbl}")
        ends = label_positions.get(end_lbl, [])
        if len(ends) != 1:
            raise ValueError(f"AccessibilityManagerService.addClient: missing or duplicate try label {end_lbl}")
        if starts[0] > ends[0]:
            raise ValueError(f"AccessibilityManagerService.addClient: invalid try range {start_lbl}..{end_lbl}")
        ranges.append((starts[0], ends[0]))
    return ranges


def _in_ranges(pos: int, ranges: list[tuple[int, int]]) -> bool:
    return any(lo <= pos <= hi for lo, hi in ranges)


def _reg_index(reg: str) -> int | None:
    return int(reg[1:]) if reg.startswith("v") and reg[1:].isdigit() else None


def _append_trampoline(body: str, lbl: str, uid_reg: str, wide_dst: str, r_end: str, nl: str) -> str:
    end_matches = list(METHOD_END_RE.finditer(body))
    if not end_matches:
        raise ValueError(f"unterminated method: {ADD_CLIENT_SIG}")
    end_match = end_matches[-1]
    trampoline = (
        f"{nl}    {lbl}{nl}"
        f"    invoke-static {{}}, Landroid/os/Binder;->getCallingUid()I{nl}"
        f"    move-result {uid_reg}{nl}"
        f"    invoke-static/range {{{uid_reg} .. {r_end}}}, {STATE_HOOK}{nl}"
        f"    move-result-wide {wide_dst}{nl}"
        f"    return-wide {wide_dst}{nl}"
    )
    return body[:end_match.start()] + trampoline + body[end_match.start():]


def _patch_add_client(body: str, nl: str, ops) -> tuple[str, bool]:
    existing_hooks = list(STATE_HOOK_LINE_RE.finditer(body))
    if not existing_hooks and STATE_HOOK not in body:
        norm_body, _base, scratch, _inject_at, _saved = ops._normalize_for_scratch(body, ["obj", "obj", "int"], 3)
        rets = list(RETURN_WIDE_RE.finditer(norm_body))
        if not rets:
            raise ValueError("AccessibilityManagerService.addClient: return-wide not found")
        uid_reg = f"v{scratch}"
        wide_dst = f"v{scratch + 1}"
        r_end = f"v{scratch + 2}"
        lbl = ops._unique_label(ADD_CLIENT_RET_LABEL, norm_body)
        patched_body = norm_body
        for m in reversed(rets):
            reg = m.group("reg")
            ind = m.group("indent")
            if reg == wide_dst:
                replacement = f"{ind}goto/32 {lbl}"
            else:
                replacement = f"{ind}move-wide/16 {wide_dst}, {reg}{nl}{ind}goto/32 {lbl}"
            patched_body = patched_body[:m.start()] + replacement + patched_body[m.end():]
        return _append_trampoline(patched_body, lbl, uid_reg, wide_dst, r_end, nl), True

    ranges = _try_ranges(body)
    has_hook_in_try = any(_in_ranges(m.start(), ranges) for m in existing_hooks)
    legacy_matches = list(LEGACY_HOOK_RETURN_RE.finditer(body))
    has_binder_in_try = any(_in_ranges(m.start("binder"), ranges) for m in legacy_matches)
    has_ret_in_try = any(_in_ranges(m.start(), ranges) for m in RETURN_WIDE_RE.finditer(body))
    if not has_hook_in_try and not has_binder_in_try and not has_ret_in_try:
        return body, False

    if not legacy_matches or len(legacy_matches) != len(existing_hooks):
        raise ValueError(
            "AccessibilityManagerService.addClient: cannot repair unrecognized inline maybeSpoofAccessibilityState hook inside try/catch"
        )
    all_rets = list(RETURN_WIDE_RE.finditer(body))
    if len(all_rets) != len(legacy_matches):
        raise ValueError(
            f"AccessibilityManagerService.addClient: cannot repair partial legacy hook coverage ({len(legacy_matches)}/{len(all_rets)})"
        )

    first = legacy_matches[0]
    uid_reg = first.group("uidReg")
    r_start = first.group("rStart")
    r_end = first.group("rEnd")
    uid_idx = _reg_index(uid_reg)
    start_idx = _reg_index(r_start)
    end_idx = _reg_index(r_end)
    if uid_idx is None or start_idx != uid_idx or end_idx != uid_idx + 2:
        raise ValueError(
            f"AccessibilityManagerService.addClient: unexpected legacy hook register range {{{r_start} .. {r_end}}} for uid {uid_reg}"
        )
    wide_dst = f"v{uid_idx + 1}"
    for m in legacy_matches:
        if m.group("uidReg") != uid_reg or m.group("rStart") != r_start or m.group("rEnd") != r_end:
            raise ValueError(
                "AccessibilityManagerService.addClient: inconsistent legacy hook scratch registers across return sites"
            )
        m_dst = m.group("wideDst")
        if m_dst is not None and m_dst != wide_dst:
            raise ValueError(
                f"AccessibilityManagerService.addClient: unexpected legacy wide destination {m_dst} (expected {wide_dst})"
            )
        if m.group("resReg") != m.group("retReg"):
            raise ValueError(
                f"AccessibilityManagerService.addClient: legacy hook move-result-wide {m.group('resReg')} does not feed return-wide {m.group('retReg')}"
            )

    lbl = ops._unique_label(ADD_CLIENT_RET_LABEL, body)
    patched_body = body
    for m in reversed(legacy_matches):
        ind = m.group("indent")
        wide_src = m.group("wideSrc") or wide_dst
        if wide_src == wide_dst:
            replacement = f"{ind}goto/32 {lbl}"
        else:
            replacement = f"{ind}move-wide/16 {wide_dst}, {wide_src}{nl}{ind}goto/32 {lbl}"
        patched_body = patched_body[:m.start()] + replacement + patched_body[m.end():]
    return _append_trampoline(patched_body, lbl, uid_reg, wide_dst, r_end, nl), True


def verify(text: str) -> None:
    if not CLASS_RE.search(text):
        raise ValueError("expected AccessibilityManagerService class")
    matched = 0
    span = _method_span(text, ADD_CLIENT_SIG)
    if span is not None:
        matched += 1
        body = text[span[0]:span[1]]
        ranges = _try_ranges(body)
        hook_matches = list(STATE_HOOK_LINE_RE.finditer(body))
        rets = list(RETURN_WIDE_RE.finditer(body))
        if not rets or len(hook_matches) != len(rets):
            raise ValueError("AccessibilityManagerService.addClient: incomplete maybeSpoofAccessibilityState hook coverage")
        for ret in rets:
            reg_name = ret.group("reg")
            reg = re.escape(reg_name)
            preceding = body[:ret.start()]
            site_re = re.compile(
                r"(?m)^[ \t]*(?P<binder>invoke-static\s*\{\},\s*Landroid/os/Binder;->getCallingUid\(\)I)[ \t]*(?:#[^\r\n]*)?" + _INS_GAP
                + r"[ \t]*move-result\s+[vp]\d+[ \t]*(?:#[^\r\n]*)?"
                + r"(?:" + _INS_GAP + r"[ \t]*move-wide(?:/16|/from16)?\s+[vp]\d+,\s*[vp]\d+[ \t]*(?:#[^\r\n]*)?)?" + _INS_GAP
                + r"[ \t]*(?P<hook>invoke-static/range\s*\{v\d+\s*\.\.\s*v\d+\},\s*"
                + re.escape(STATE_HOOK) + r")[ \t]*(?:#[^\r\n]*)?" + _INS_GAP
                + rf"[ \t]*move-result-wide\s+{reg}[ \t]*(?:#[^\r\n]*)?" + _TRAILING_META + r"\Z"
            )
            site = site_re.search(preceding)
            if site is None:
                raise ValueError(f"AccessibilityManagerService.addClient: hook must directly feed return-wide {reg_name}")
            if _in_ranges(site.start("binder"), ranges):
                raise ValueError("AccessibilityManagerService.addClient: Binder.getCallingUid() must be outside try/catch ranges")
            if _in_ranges(site.start("hook"), ranges):
                raise ValueError("AccessibilityManagerService.addClient: maybeSpoofAccessibilityState hook must be outside try/catch ranges")
            if _in_ranges(ret.start(), ranges):
                raise ValueError(f"AccessibilityManagerService.addClient: return-wide {reg_name} must be outside try/catch ranges")

    for sig, label in (
        (ENABLED_LIST_SIG, "getEnabledAccessibilityServiceList"),
        (INSTALLED_LIST_PARCELED_SIG, "getInstalledAccessibilityServiceList"),
        (INSTALLED_LIST_LIST_SIG, "getInstalledAccessibilityServiceList"),
    ):
        span = _method_span(text, sig)
        if span is None:
            continue
        matched += 1
        body = text[span[0]:span[1]]
        if body.count(HIDE_HOOK) != 1:
            raise ValueError(f"AccessibilityManagerService.{label}: missing shouldHideAccessibilityForUid hook")
        hide_seq = re.search(
            r"invoke-static/range\s*\{(v\d+)\s*\.\.\s*\1\},\s*"
            + re.escape(HIDE_HOOK)
            + _WS_OR_META + r"move-result\s+\1"
            + _WS_OR_META + r"if-eqz\s+\1,\s*(:[A-Za-z0-9_$]+)"
            + _WS_OR_META + r"invoke-static\s*\{\},\s*(?:Ljava/util/Collections;|Landroid/content/pm/ParceledListSlice;)->emptyList\(\)[^\r\n]+"
            + _WS_OR_META + r"move-result-object\s+\1"
            + _WS_OR_META + r"return-object\s+\1"
            + _WS_OR_META + r"\2\b",
            body,
        )
        if hide_seq is None:
            raise ValueError(f"AccessibilityManagerService.{label}: invalid shouldHideAccessibilityForUid control flow")
        branch_label = hide_seq.group(2)
        if len(re.findall(rf"(?m)^[ \t]*{re.escape(branch_label)}[ \t\r]*$", body)) != 1:
            raise ValueError(f"AccessibilityManagerService.{label}: duplicate branch target label {branch_label}")

    if matched < 1:
        raise ValueError("AccessibilityManagerService: no target methods found")


def patch(content: str) -> tuple[str, bool]:
    if not CLASS_RE.search(content):
        raise ValueError("expected AccessibilityManagerService class")
    ops = _load_ops()
    text = content
    changed = False
    matched = 0
    nl = "\r\n" if "\r\n" in text else "\n"

    span = _method_span(text, ADD_CLIENT_SIG)
    if span is not None:
        matched += 1
        patched_body, body_changed = _patch_add_client(text[span[0]:span[1]], nl, ops)
        if body_changed:
            text = text[:span[0]] + patched_body + text[span[1]:]
            changed = True

    list_specs = (
        (
            ENABLED_LIST_SIG,
            ["obj", "int", "int"],
            "invoke-static {}, Ljava/util/Collections;->emptyList()Ljava/util/List;",
            ":cond_kaorios_a11y_enabled_stock",
        ),
        (
            INSTALLED_LIST_PARCELED_SIG,
            ["obj", "int"],
            "invoke-static {}, Landroid/content/pm/ParceledListSlice;->emptyList()Landroid/content/pm/ParceledListSlice;",
            ":cond_kaorios_a11y_installed_stock",
        ),
        (
            INSTALLED_LIST_LIST_SIG,
            ["obj", "int"],
            "invoke-static {}, Ljava/util/Collections;->emptyList()Ljava/util/List;",
            ":cond_kaorios_a11y_installed_stock",
        ),
    )

    for sig, ptypes, empty_stmt, base_lbl in list_specs:
        span = _method_span(text, sig)
        if span is None:
            continue
        matched += 1
        body = text[span[0]:span[1]]
        if HIDE_HOOK in body:
            continue
        norm_body, _base, scratch, inject_at, _saved = ops._normalize_for_scratch(body, ptypes, 1)
        lbl_name = ops._unique_label(base_lbl, norm_body)
        block = (
            f"    invoke-static {{}}, Landroid/os/Binder;->getCallingUid()I{nl}"
            f"    move-result v{scratch}{nl}"
            f"    invoke-static/range {{v{scratch} .. v{scratch}}}, {HIDE_HOOK}{nl}"
            f"    move-result v{scratch}{nl}"
            f"    if-eqz v{scratch}, {lbl_name}{nl}"
            f"    {empty_stmt}{nl}"
            f"    move-result-object v{scratch}{nl}"
            f"    return-object v{scratch}{nl}"
            f"    {lbl_name}{nl}"
        )
        text = text[:span[0]] + norm_body[:inject_at] + block + norm_body[inject_at:] + text[span[1]:]
        changed = True

    if matched < 1:
        raise ValueError("AccessibilityManagerService: no target methods found")
    verify(text)
    return text, changed


def main() -> None:
    parser = argparse.ArgumentParser(description="Patch AccessibilityManagerService in decompiled services smali.")
    parser.add_argument("smali", type=Path)
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    original = args.smali.read_bytes().decode("utf-8")
    if args.check_only:
        verify(original)
        print("OK: AccessibilityManagerService smali verified")
        return
    patched, changed = patch(original)
    if changed:
        args.smali.write_bytes(patched.encode("utf-8"))
    print("patched" if changed else "already patched")


if __name__ == "__main__":
    main()
