# -*- coding: utf-8 -*-
import argparse
import importlib
import os
import sys
from typing import Any, Sequence

from fast_grpc.app import FastGRPC


def load_app_target(target: str) -> FastGRPC:
    """Import and return a FastGRPC instance from a 'module:attr' target string."""
    if ":" not in target:
        raise ValueError(
            f"Invalid app target {target!r}: expected 'module:attr' format"
        )
    module_path, attr_path = target.split(":", 1)
    if not module_path or not attr_path:
        raise ValueError(
            f"Invalid app target {target!r}: expected 'module:attr' format"
        )

    cwd = os.getcwd()
    if cwd not in sys.path:
        sys.path.insert(0, cwd)

    importlib.invalidate_caches()
    module = importlib.import_module(module_path)
    obj: Any = module
    for part in attr_path.split("."):
        if not hasattr(obj, part):
            raise ValueError(
                f"Target {target!r} not found: missing attribute {part!r}"
            )
        obj = getattr(obj, part)

    if not isinstance(obj, FastGRPC):
        raise ValueError(
            f"Target {target!r} resolved to {type(obj).__name__}, expected FastGRPC"
        )
    return obj


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fast-grpc",
        description="Build-time schema and protobuf tooling for FastGRPC.",
    )
    subparsers = parser.add_subparsers(dest="group", required=True)

    proto_parser = subparsers.add_parser(
        "proto", help="Export or compile .proto schemas from a FastGRPC app."
    )
    proto_subparsers = proto_parser.add_subparsers(dest="proto_cmd", required=True)

    export_parser = proto_subparsers.add_parser(
        "export", help="Export .proto files from a FastGRPC app."
    )
    export_parser.add_argument("target", help="App target in 'module:attr' format")
    export_parser.add_argument(
        "-o", "--out", default=".", help="Output directory for .proto files"
    )
    export_parser.add_argument(
        "--strict-numbers",
        action="store_true",
        default=False,
        help="Require explicit ProtoField numbers on all model fields",
    )

    compile_parser = proto_subparsers.add_parser(
        "compile", help="Export and compile .proto files into pb2 stubs."
    )
    compile_parser.add_argument("target", help="App target in 'module:attr' format")
    compile_parser.add_argument(
        "-o", "--out", default=".", help="Output directory for exported .proto files"
    )
    compile_parser.add_argument(
        "--python-out",
        default=None,
        help="Output directory for *_pb2.py (defaults to --out)",
    )
    compile_parser.add_argument(
        "--grpc-python-out",
        default=None,
        help="Output directory for *_pb2_grpc.py (defaults to --python-out)",
    )
    compile_parser.add_argument(
        "--mypy",
        action="store_true",
        default=False,
        help="Generate *_pb2.pyi mypy stubs via protoc",
    )
    compile_parser.add_argument(
        "-I",
        "--proto-path",
        dest="proto_paths",
        action="append",
        default=[],
        help="Additional proto import search path (repeatable)",
    )
    compile_parser.add_argument(
        "--strict-numbers",
        action="store_true",
        default=False,
        help="Require explicit ProtoField numbers on all model fields",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    strict_override: bool | None = True if args.strict_numbers else None

    try:
        app = load_app_target(args.target)
        if args.group == "proto" and args.proto_cmd == "export":
            paths = app.export_proto(
                args.out, strict_field_numbers=strict_override
            )
        elif args.group == "proto" and args.proto_cmd == "compile":
            paths = app.compile_proto(
                args.out,
                python_out=args.python_out,
                grpc_python_out=args.grpc_python_out,
                proto_paths=args.proto_paths,
                generate_mypy=args.mypy,
                strict_field_numbers=strict_override,
            )
        else:
            parser.error("Unknown command")

        for path in paths:
            print(path)
        return 0
    except (ValueError, ImportError, RuntimeError, FileNotFoundError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
