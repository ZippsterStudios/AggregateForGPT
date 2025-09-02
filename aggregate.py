#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
aggregate_all_inputs.py

Aggregate text/code files from a directory tree into a single output file.

Supports THREE input styles:
  1) JSON/TOML spec file via CLI:
       python aggregate_all_inputs.py --spec ./spec.json
       python aggregate_all_inputs.py --spec ./spec.toml
  2) Direct Python dict (same shape as JSON/TOML) via run_spec(spec_dict)
  3) A deliberate class AggregateData() with a dict-backed self.config[..] and a
     very explicit InitConfig(root, input, output, include, exclude) method.

The "deliberate" AggregateData makes it crystal clear what parameters exist by
setting the fields directly on self.config, e.g.:
    self.config['root'] = ...
    self.config['input'] = ...
    self.config['output'] = ...
    self.config['include'] = ...
    self.config['exclude'] = ...

You can also set other optional parameters on AggregateData using SetAdvanced().

SPEC (dict/JSON/TOML) FORMAT:

{
  "jobs": [
    {
      "root": "./project",
      "output": "./bundle.txt",
      "extensions": [".py", ".md", ".txt"],   # or use "input": [".py", ".md"]
      "include": ["src/**", "docs/**"],       # optional
      "exclude": ["**/__pycache__/**"],       # optional
      "follow_symlinks": false,               # optional
      "relative_paths_in_output": true,       # optional
      "max_file_bytes": 10485760,             # optional
      "encoding_preferred": "utf-8",          # optional
      "header_template": "===== BEGIN FILE: {path} =====", # optional
      "footer_template": "===== END FILE: {path} =====",   # optional
      "separator": "\n"                        # optional
    }
  ]
}

This script performs:
  - Validation and normalization of all inputs.
  - Deterministic file ordering.
  - Binary sniffing to skip non-text files.
  - Safe encoding handling with fallbacks.
  - Atomic-like writes (temp -> replace).

Tested with Python 3.11+ (uses tomllib for TOML).
"""

from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple

# tomllib is in stdlib on Python 3.11+
try:
    import tomllib  # type: ignore[attr-defined]
except Exception:
    tomllib = None


# =============================================================================
# Errors
# =============================================================================

class SpecError(ValueError):
    pass


# =============================================================================
# Utility helpers
# =============================================================================

def is_binary_bytes(sample: bytes) -> bool:
    """
    Heuristic check for binary content. Flags if NUL byte present or if
    a significant portion of bytes fall outside typical text range.
    """
    if b"\x00" in sample:
        return True
    if not sample:
        return False
    texty = bytearray(range(32, 127)) + b"\n\r\t\b\f"
    non_text_ratio = sum(ch not in texty for ch in sample) / len(sample)
    return non_text_ratio > 0.30


def sniff_binary(path: Path, read_bytes: int = 2048) -> bool:
    """
    Read a small prefix to decide if file is binary. If unreadable, treat as binary.
    """
    try:
        with path.open("rb") as f:
            sample = f.read(read_bytes)
        return is_binary_bytes(sample)
    except Exception:
        return True


def normalize_ext(ext: str) -> str:
    """
    Ensure extensions start with dot and are lowercase (e.g., '.py').
    """
    ext = ext.strip()
    if not ext:
        return ext
    if not ext.startswith("."):
        ext = "." + ext
    return ext.lower()


def _coerce_str(val: Any, name: str) -> str:
    if isinstance(val, str):
        return val
    raise SpecError(f"Field '{name}' must be a string")


def _coerce_int(val: Any, name: str) -> int:
    if isinstance(val, int) and val >= 0:
        return val
    raise SpecError(f"Field '{name}' must be a non-negative integer")


def _coerce_bool(val: Any, name: str) -> bool:
    if isinstance(val, bool):
        return val
    raise SpecError(f"Field '{name}' must be boolean")


def _coerce_str_list(val: Any, name: str) -> List[str]:
    if isinstance(val, list) and all(isinstance(x, str) for x in val):
        return list(val)
    raise SpecError(f"Field '{name}' must be a list of strings")


def _normalize_extensions(exts: Iterable[str]) -> Tuple[str, ...]:
    return tuple(normalize_ext(e) for e in exts if isinstance(e, str) and e.strip())


def match_any_glob(path: Path, patterns: Sequence[str], root: Path) -> bool:
    """
    Match a path against a list of glob patterns relative to root.
    """
    if not patterns:
        return False
    rel_posix = path.relative_to(root).as_posix()
    rel_path = Path(rel_posix)
    for pat in patterns:
        if rel_path.match(pat):
            return True
    return False


# =============================================================================
# Deliberate config class (dictionary-backed)
# =============================================================================

class AggregateData:
    """
    A very explicit, deliberate configuration class that stores everything in
    self.config[...] so it's obvious which parameters exist and are required.
    """

    def __init__(self):
        # Required (set to None initially for clarity)
        self.config: Dict[str, Any] = {}
        self.config['root'] = None     # directory to scan
        self.config['input'] = None    # list/tuple of extensions (e.g., ['.py','.md'])
        self.config['output'] = None   # output file path
        self.config['include'] = None  # list of glob patterns (relative to root)
        self.config['exclude'] = None  # list of glob patterns (relative to root)

        # Optional / advanced (with sensible defaults)
        self.config['follow_symlinks'] = False
        self.config['relative_paths_in_output'] = False
        self.config['max_file_bytes'] = 10 * 1024 * 1024
        self.config['encoding_preferred'] = "utf-8"
        self.config['header_template'] = "===== BEGIN FILE: {path} ====="
        self.config['footer_template'] = "===== END FILE: {path} ====="
        self.config['separator'] = "\n"

    def InitConfig(self, root, input, output, include, exclude):
        """
        EXACT API you requested: deliberately sets the core required values.
        """
        self.config['root'] = root
        self.config['input'] = input
        self.config['output'] = output
        self.config['include'] = include
        self.config['exclude'] = exclude

    def SetAdvanced(
        self,
        *,
        follow_symlinks: Optional[bool] = None,
        relative_paths_in_output: Optional[bool] = None,
        max_file_bytes: Optional[int] = None,
        encoding_preferred: Optional[str] = None,
        header_template: Optional[str] = None,
        footer_template: Optional[str] = None,
        separator: Optional[str] = None,
    ) -> None:
        """
        Optional: set advanced/optional parameters explicitly.
        """
        if follow_symlinks is not None:
            self.config['follow_symlinks'] = bool(follow_symlinks)
        if relative_paths_in_output is not None:
            self.config['relative_paths_in_output'] = bool(relative_paths_in_output)
        if max_file_bytes is not None:
            if not isinstance(max_file_bytes, int) or max_file_bytes < 0:
                raise SpecError("max_file_bytes must be a non-negative integer")
            self.config['max_file_bytes'] = max_file_bytes
        if encoding_preferred is not None:
            if not isinstance(encoding_preferred, str):
                raise SpecError("encoding_preferred must be a string")
            self.config['encoding_preferred'] = encoding_preferred
        if header_template is not None:
            self.config['header_template'] = str(header_template)
        if footer_template is not None:
            self.config['footer_template'] = str(footer_template)
        if separator is not None:
            self.config['separator'] = str(separator)

    def to_job_dict(self) -> Dict[str, Any]:
        """
        Convert this AggregateData into the same dict shape a single SPEC job uses.
        ('input' is accepted as an alias for 'extensions' by our parsers.)
        """
        d = dict(self.config)
        if d['root'] is None or d['input'] is None or d['output'] is None:
            raise SpecError("AggregateData requires 'root', 'input' (extensions), and 'output' to be set via InitConfig().")
        if d['include'] is None:
            d['include'] = []
        if d['exclude'] is None:
            d['exclude'] = []
        return {
            "root": d['root'],
            "output": d['output'],
            "input": d['input'],
            "extensions": d['input'],
            "include": d['include'],
            "exclude": d['exclude'],
            "follow_symlinks": d['follow_symlinks'],
            "relative_paths_in_output": d['relative_paths_in_output'],
            "max_file_bytes": d['max_file_bytes'],
            "encoding_preferred": d['encoding_preferred'],
            "header_template": d['header_template'],
            "footer_template": d['footer_template'],
            "separator": d['separator'],
        }


# =============================================================================
# Core aggregation machinery
# =============================================================================

class AggregatorConfig:
    """
    Internal normalized config object.
    """
    def __init__(
        self,
        root: Path,
        extensions: Tuple[str, ...],
        include: Tuple[str, ...],
        exclude: Tuple[str, ...],
        follow_symlinks: bool,
        max_file_bytes: int,
        relative_paths_in_output: bool,
        encoding_preferred: str,
        header_template: str,
        footer_template: str,
        separator: str,
    ):
        self.root = root
        self.extensions = extensions
        self.include = include
        self.exclude = exclude
        self.follow_symlinks = follow_symlinks
        self.max_file_bytes = max_file_bytes
        self.relative_paths_in_output = relative_paths_in_output
        self.encoding_preferred = encoding_preferred
        self.header_template = header_template
        self.footer_template = footer_template
        self.separator = separator

    def show_path(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix() if self.relative_paths_in_output else str(path.resolve())


class FileCollector:
    def __init__(self, config: AggregatorConfig) -> None:
        self.cfg = config
        self._exts: Set[str] = set(self.cfg.extensions)

    def iter_files(self) -> Iterator[Path]:
        root = self.cfg.root
        if not root.exists() or not root.is_dir():
            return

        for dirpath, dirnames, filenames in os.walk(root, followlinks=self.cfg.follow_symlinks):
            current_dir = Path(dirpath)

            # Prune excluded directories
            keep_dirs = []
            for d in dirnames:
                candidate = current_dir / d
                if match_any_glob(candidate, self.cfg.exclude, root):
                    continue
                keep_dirs.append(d)
            dirnames[:] = keep_dirs

            for fname in filenames:
                p = current_dir / fname

                if match_any_glob(p, self.cfg.exclude, root):
                    continue
                if self.cfg.include and not match_any_glob(p, self.cfg.include, root):
                    continue
                if self._exts and p.suffix.lower() not in self._exts:
                    continue

                try:
                    if p.stat().st_size > self.cfg.max_file_bytes:
                        continue
                except OSError:
                    continue

                if sniff_binary(p):
                    continue

                yield p


class SafeTextReader:
    def __init__(self, preferred_encoding: str = "utf-8") -> None:
        self.preferred = preferred_encoding

    def read_text(self, path: Path) -> str:
        try:
            return path.read_text(encoding=self.preferred)
        except Exception:
            try:
                data = path.read_bytes()
            except Exception:
                return ""
            try:
                return data.decode(self.preferred, errors="replace")
            except Exception:
                try:
                    return data.decode("latin-1")
                except Exception:
                    return ""


class OutputWriter:
    def __init__(self, encoding: str = "utf-8") -> None:
        self.encoding = encoding

    def write_text(self, path: Path, content: str) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        path.parent.mkdir(parents=True, exist_ok=True)
        with io.open(tmp, "w", encoding=self.encoding, newline="\n") as f:
            f.write(content)
        tmp.replace(path)


class ContentAggregator:
    def __init__(self, config: AggregatorConfig, collector: FileCollector, reader: SafeTextReader) -> None:
        self.cfg = config
        self.collector = collector
        self.reader = reader

    def aggregate(self) -> str:
        parts: List[str] = []
        files = sorted(self.collector.iter_files(), key=lambda p: p.as_posix())

        for p in files:
            shown = self.cfg.show_path(p)
            header = self.cfg.header_template.format(path=shown)
            footer = self.cfg.footer_template.format(path=shown)
            body = self.reader.read_text(p)
            if body and not body.endswith("\n"):
                body += "\n"
            parts.append(f"{header}\n{body}{footer}")

        return self.cfg.separator.join(parts)


# =============================================================================
# Help / Examples (MODULE-LEVEL: named exactly `help`)
# =============================================================================

def help(print_examples: bool = True) -> str:  # noqa: A001 - intentionally named `help`
    """
    Return (and optionally print) a comprehensive help guide with examples
    for using AggregateData, dict-based specs, and JSON/TOML.

    Args:
        print_examples: if True, prints to console as well as returning string.
    """
    examples = r"""
===========================================================
AggregateData / Spec Usage Guide
===========================================================

1) Using the deliberate class AggregateData
-------------------------------------------

from aggregate_all_inputs import AggregateData, run_aggregate_data

ad = AggregateData()
ad.InitConfig(
    root="./my_project",
    input=[".py", ".md"],          # extensions
    output="./out/bundle.txt",
    include=["src/**", "docs/**"],
    exclude=["**/__pycache__/**"]
)
ad.SetAdvanced(
    relative_paths_in_output=True,
    header_template="===== BEGIN FILE: {path} =====",
    footer_template="===== END FILE: {path} =====",
    separator="\n\n"
)

result_path = run_aggregate_data(ad)
print("Wrote:", result_path)


2) Running multiple AggregateData jobs at once
----------------------------------------------

from aggregate_all_inputs import AggregateData, run_many_aggregate_data

job1 = AggregateData()
job1.InitConfig("./proj1", [".py"], "./out/proj1.txt", ["src/**"], [])
job2 = AggregateData()
job2.InitConfig("./proj2", [".md"], "./out/proj2.txt", ["docs/**"], [])

results = run_many_aggregate_data([job1, job2])
print("Wrote:", results)


3) Dict-based usage (same structure as JSON/TOML)
-------------------------------------------------

from aggregate_all_inputs import run_spec

SPEC = {
  "jobs": [
    {
      "root": "./my_project",
      "output": "./out/bundle.txt",
      "input": [".py", ".md"],   # or "extensions": [".py", ".md"]
      "include": ["src/**", "docs/**"],
      "exclude": ["**/__pycache__/**"],
      "relative_paths_in_output": True
    }
  ]
}

outputs = run_spec(SPEC)
print("Wrote:", outputs)


4) JSON Spec File (spec.json)
-----------------------------

{
  "jobs": [
    {
      "root": "./my_project",
      "output": "./out/bundle.txt",
      "input": [".py", ".md"],
      "include": ["src/**", "docs/**"],
      "exclude": ["**/__pycache__/**"],
      "relative_paths_in_output": true,
      "header_template": "===== BEGIN FILE: {path} =====",
      "footer_template": "===== END FILE: {path} =====",
      "separator": "\\n\\n"
    }
  ]
}

Run from CLI:
    python aggregate_all_inputs.py --spec spec.json


5) TOML Spec File (spec.toml)
-----------------------------

[[jobs]]
root = "./my_project"
output = "./out/bundle.txt"
input = [".py", ".md"]
include = ["src/**", "docs/**"]
exclude = ["**/__pycache__/**"]
relative_paths_in_output = true
header_template = "===== BEGIN FILE: {path} ====="
footer_template = "===== END FILE: {path} ====="
separator = "\\n\\n"

Run from CLI:
    python aggregate_all_inputs.py --spec spec.toml


6) Advanced options with AggregateData
--------------------------------------

ad = AggregateData()
ad.InitConfig("./proj", [".py"], "./out.txt", [], [])
# Override advanced options
ad.SetAdvanced(
    follow_symlinks=True,
    relative_paths_in_output=True,
    max_file_bytes=2_000_000,
    encoding_preferred="utf-8",
    header_template="<<< {path} >>>",
    footer_template="<<< END {path} >>>",
    separator="\n\n---\n\n"
)

run_aggregate_data(ad)

===========================================================
    """.strip()

    if print_examples:
        print(examples)
    return examples


# =============================================================================
# Converters / Validators for dict / JSON / TOML / AggregateData
# =============================================================================

def _job_from_dict(d: Dict[str, Any]) -> Tuple[AggregatorConfig, Path]:
    """
    Parse a single job dict into (AggregatorConfig, output_path) with validation/normalization.

    Accepts either:
      - 'extensions': list[str], OR
      - 'input': list[str]  (alias for 'extensions', your preferred name)

    If both exist, 'input' takes precedence.
    """
    if not isinstance(d, dict):
        raise SpecError("Each job must be an object/dict")

    # Required
    if "root" not in d:
        raise SpecError("Job is missing required field 'root'")
    if "output" not in d:
        raise SpecError("Job is missing required field 'output'")

    # Extensions: prefer 'input' if provided; fallback to 'extensions'
    exts_val = d.get("input", d.get("extensions", None))
    if exts_val is None:
        raise SpecError("Job is missing required field 'input' (extensions) or 'extensions'")

    root = Path(_coerce_str(d["root"], "root")).resolve()
    output = Path(_coerce_str(d["output"], "output")).resolve()
    extensions = _normalize_extensions(_coerce_str_list(exts_val, "input/extensions"))
    if not extensions:
        raise SpecError("'input/extensions' must contain at least one non-empty string (e.g., '.py')")

    include = tuple(_coerce_str_list(d.get("include", []), "include"))
    exclude = tuple(_coerce_str_list(d.get("exclude", []), "exclude"))
    follow_symlinks = _coerce_bool(d.get("follow_symlinks", False), "follow_symlinks")
    relative_paths_in_output = _coerce_bool(d.get("relative_paths_in_output", False), "relative_paths_in_output")
    max_file_bytes = _coerce_int(d.get("max_file_bytes", 10 * 1024 * 1024), "max_file_bytes")
    encoding_preferred = _coerce_str(d.get("encoding_preferred", "utf-8"), "encoding_preferred")
    header_template = _coerce_str(d.get("header_template", "===== BEGIN FILE: {path} ====="), "header_template")
    footer_template = _coerce_str(d.get("footer_template", "===== END FILE: {path} ====="), "footer_template")
    separator = _coerce_str(d.get("separator", "\n"), "separator")

    cfg = AggregatorConfig(
        root=root,
        extensions=extensions,
        include=include,
        exclude=exclude,
        follow_symlinks=follow_symlinks,
        max_file_bytes=max_file_bytes,
        relative_paths_in_output=relative_paths_in_output,
        encoding_preferred=encoding_preferred,
        header_template=header_template,
        footer_template=footer_template,
        separator=separator,
    )

    return cfg, output


def _spec_from_dict(spec: Dict[str, Any]) -> List[Tuple[AggregatorConfig, Path]]:
    """
    Parse a full SPEC dict into list of (AggregatorConfig, output) jobs.
    """
    if not isinstance(spec, dict):
        raise SpecError("SPEC must be a dict/object")
    jobs_val = spec.get("jobs", None)
    if jobs_val is None:
        raise SpecError("SPEC is missing 'jobs' list")
    if not isinstance(jobs_val, list) or not jobs_val:
        raise SpecError("'jobs' must be a non-empty list")
    jobs: List[Tuple[AggregatorConfig, Path]] = []
    for j in jobs_val:
        cfg, out = _job_from_dict(j)
        jobs.append((cfg, out))
    return jobs


def _spec_from_aggregate_data_list(items: Sequence[AggregateData]) -> List[Tuple[AggregatorConfig, Path]]:
    """
    Convert a list of AggregateData (deliberate configs) into normalized jobs.
    """
    dict_jobs = [ad.to_job_dict() for ad in items]
    return _spec_from_dict({"jobs": dict_jobs})


# =============================================================================
# Public API
# =============================================================================

def run_job(config: AggregatorConfig, output_path: Path) -> Path:
    collector = FileCollector(config)
    reader = SafeTextReader(config.encoding_preferred)
    aggregator = ContentAggregator(config, collector, reader)
    writer = OutputWriter(encoding=config.encoding_preferred)
    aggregated = aggregator.aggregate()
    writer.write_text(output_path, aggregated)
    return output_path


def run_spec(spec_dict: Dict[str, Any]) -> List[Path]:
    """
    Validate and run a SPEC dict. Returns list of written output paths.
    """
    jobs = _spec_from_dict(spec_dict)
    outputs: List[Path] = []
    for cfg, out in jobs:
        outputs.append(run_job(cfg, out))
    return outputs


def run_aggregate_data(ad: AggregateData) -> Path:
    """
    Run one deliberate AggregateData config.
    """
    cfg, out = _job_from_dict(ad.to_job_dict())
    return run_job(cfg, out)


def run_many_aggregate_data(items: Sequence[AggregateData]) -> List[Path]:
    """
    Run many deliberate AggregateData configs.
    """
    jobs = _spec_from_aggregate_data_list(items)
    outputs: List[Path] = []
    for cfg, out in jobs:
        outputs.append(run_job(cfg, out))
    return outputs


# =============================================================================
# Spec file loaders (JSON/TOML)
# =============================================================================

def load_spec_file(path: Path) -> Dict[str, Any]:
    suffix = path.suffix.lower()
    if suffix == ".json":
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    if suffix == ".toml":
        if tomllib is None:
            raise SpecError("TOML requested but 'tomllib' is not available (Python 3.11+ required).")
        with path.open("rb") as f:
            return tomllib.load(f)
    raise SpecError(f"Unsupported spec format '{suffix}'. Use .json or .toml")


# =============================================================================
# CLI
# =============================================================================

def build_parser() -> argparse.ArgumentParser:
    # add_help=False so we can repurpose -h/--help for our examples
    p = argparse.ArgumentParser(
        description="Aggregate files via JSON/TOML spec (or import as library for dict/AggregateData).",
        add_help=False,
    )
    # Our examples help
    p.add_argument(
        "-h", "--help",
        action="store_true",
        dest="help_examples",
        help="Show detailed usage *examples* for AggregateData, dicts, and JSON/TOML specs.",
    )
    # Normal argparse-style option reference
    p.add_argument(
        "--usage",
        action="store_true",
        help="Show CLI option reference (argparse help).",
    )
    # Actual action
    p.add_argument(
        "--spec",
        type=Path,
        help="Path to a .json or .toml spec describing one or more aggregation jobs.",
    )
    return p


def parse_args(argv: Optional[Sequence[str]] = None) -> tuple[argparse.ArgumentParser, argparse.Namespace]:
    parser = build_parser()
    args = parser.parse_args(argv)
    return parser, args


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser, args = parse_args(argv)

    # --help (examples)
    if getattr(args, "help_examples", False):
        help(print_examples=True)  # intentionally calls our module-level `help()`
        return 0

    # --usage (argparse-style)
    if getattr(args, "usage", False):
        parser.print_help()
        return 0

    # --spec
    if args.spec:
        spec_path: Path = args.spec
        try:
            data = load_spec_file(spec_path)
            outputs = run_spec(data)
        except SpecError as se:
            print(f"[SPEC ERROR] {se}")
            return 2
        except FileNotFoundError as fe:
            print(f"[IO ERROR] {fe}")
            return 3
        except Exception as e:
            print(f"[ERROR] {e}")
            return 1
        for out in outputs:
            print(f"[OK] Wrote: {out}")
        return 0

    # Nothing provided: show examples by default (or swap to parser.print_help() if you prefer)
    help(print_examples=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
