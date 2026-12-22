#!/usr/bin/env python3
"""Verify decompiled services.jar smali tree contains the exact Kaorios HMA visibility hook."""
from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path


def _load_sibling(filename: str, module_name: str):
    path = Path(__file__).with_name(filename)
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_patcher():
    return _load_sibling("patch-services-a17.py", "services_patcher")


def find_computer_engine(smali_root: Path) -> Path:
    matches = sorted(smali_root.rglob("com/android/server/pm/ComputerEngine.smali"))
    if len(matches) != 1:
        raise ValueError(
            "expected exactly one com/android/server/pm/ComputerEngine.smali below "
            f"{smali_root}; found {len(matches)}"
        )
    return matches[0]


def verify_caller(smali_root: Path) -> Path:
    computer_engine = find_computer_engine(smali_root)
    load_patcher().verify(computer_engine.read_bytes().decode("utf-8"))

    apps_filter = sorted(smali_root.rglob("com/android/server/pm/AppsFilterBase.smali"))
    if apps_filter:
        if len(apps_filter) != 1:
            raise ValueError(f"expected at most one AppsFilterBase.smali; found {len(apps_filter)}")
        _load_sibling("patch-appsfilter-a17.py", "appsfilter_patcher").verify(
            apps_filter[0].read_bytes().decode("utf-8")
        )

    a11y = sorted(smali_root.rglob("com/android/server/accessibility/AccessibilityManagerService.smali"))
    if a11y:
        if len(a11y) != 1:
            raise ValueError(f"expected at most one AccessibilityManagerService.smali; found {len(a11y)}")
        _load_sibling("patch-accessibility-a17.py", "accessibility_patcher").verify(
            a11y[0].read_bytes().decode("utf-8")
        )

    return computer_engine


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Verify services.jar smali contains Kaorios v2.0.6.4 hooks."
    )
    parser.add_argument("smali_root", type=Path)
    args = parser.parse_args()
    caller = verify_caller(args.smali_root)
    print(f"verified caller {caller}")


if __name__ == "__main__":
    main()
