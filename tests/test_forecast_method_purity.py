import ast
import importlib
import multiprocessing
import pkgutil
import sys
from importlib.resources import files
from pathlib import Path

import pytest

PACKAGE = "pyracast.forecast_method"
CLOCK = {"datetime.datetime.now", "datetime.date.today", "time.time"}


def _pure_import(module: str) -> bool:
    return module.split(".")[0] in sys.stdlib_module_names | {"numpy"} or (
        module == PACKAGE or module.startswith(f"{PACKAGE}.")
    )


def _imported_names(tree: ast.AST) -> dict[str, str]:
    names = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert _pure_import(alias.name), alias.name
                binding = alias.name.split(".")[0]
                names[alias.asname or binding] = alias.name if alias.asname else binding
        elif isinstance(node, ast.ImportFrom):
            assert node.level <= 1, node.level
            module = node.module or ""
            if node.level == 1:
                module = f"{PACKAGE}.{module}".rstrip(".")
            for alias in node.names:
                qualified = f"{module}.{alias.name}"
                assert _pure_import(qualified), qualified
                names[alias.asname or alias.name] = qualified
    return names


def _qualified_name(node: ast.expr, names: dict[str, str]) -> str:
    if isinstance(node, ast.Name):
        return names.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        return f"{_qualified_name(node.value, names)}.{node.attr}"
    return ""


def test_forecast_calculations_import_only_numerics_and_read_no_clock() -> None:
    package = importlib.import_module(PACKAGE)
    root = Path(package.__path__[0])
    for source in root.rglob("*.py"):
        tree = ast.parse(source.read_text("utf-8"), filename=str(source))
        names = _imported_names(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                assert _qualified_name(node.func, names) not in CLOCK, (source.name, node.lineno)


def _loaded_frameworks() -> set[str]:
    package = importlib.import_module(PACKAGE)
    for module in pkgutil.walk_packages(package.__path__, f"{PACKAGE}."):
        importlib.import_module(module.name)
    return {name.split(".")[0] for name in sys.modules} & {"django", "pandas", "pvlib"}


@pytest.mark.subprocess
def test_importing_every_calculation_module_loads_no_frameworks() -> None:
    importlib.import_module(PACKAGE)
    with multiprocessing.get_context("spawn").Pool(1) as pool:
        assert pool.apply_async(_loaded_frameworks).get(timeout=30) == set()


def test_derived_calculations_ship_with_their_license() -> None:
    importlib.import_module(PACKAGE)
    package = files(PACKAGE)
    license_text = package.joinpath("LICENSE-pvlib.txt").read_text(encoding="utf-8")
    assert "Redistribution and use in source and binary forms" in license_text
    for module in ("spa.py", "sun.py", "irradiance.py", "chain.py"):
        source = package.joinpath(module).read_text(encoding="utf-8")
        assert "pvlib 0.16.1" in source.splitlines()[0]
        assert "LICENSE-pvlib.txt" in source.splitlines()[0]
