"""Enforce Home Assistant's line coverage requirements per integration module."""

from pathlib import Path

from coverage import Coverage

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    coverage = Coverage(
        data_file=str(ROOT / ".pytest_cache" / ".coverage"),
        config_file=str(ROOT / "pyproject.toml"),
    )
    coverage.load()
    coverage.report(show_missing=True)
    modules = sorted((ROOT / "custom_components").glob("*/**/*.py"))
    if not modules:
        print("No integration modules found under custom_components")
        return 1
    passed = True
    for module in modules:
        _, statements, _, missed, _ = coverage.analysis2(str(module))
        if module.stem == "config_flow" and missed:
            print(f"{module}: needs 100% line coverage")
            passed = False
        elif missed and len(missed) * 20 >= len(statements):
            print(f"{module}: needs more than 95% line coverage")
            passed = False
    return int(not passed)


if __name__ == "__main__":
    raise SystemExit(main())
