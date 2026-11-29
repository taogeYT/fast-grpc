# -*- coding: utf-8 -*-
import argparse
import importlib
import os
import sys
from pathlib import Path
from typing import Any, Sequence

from fast_grpc.app import FastGRPC
from fast_grpc.client_gen import ClientGenerator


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
            raise ValueError(f"Target {target!r} not found: missing attribute {part!r}")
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

    client_parser = subparsers.add_parser(
        "client", help="Generate standalone Python gRPC clients."
    )
    client_subparsers = client_parser.add_subparsers(dest="client_cmd", required=True)

    gen_parser = client_subparsers.add_parser(
        "generate",
        help="Generate a self-contained Python gRPC client from an app target or .proto file.",
    )
    gen_parser.add_argument(
        "target",
        nargs="?",
        default=None,
        help="App target in 'module:attr' format",
    )
    gen_parser.add_argument(
        "--proto",
        default=None,
        help="Path to a .proto file to generate client from",
    )
    gen_parser.add_argument(
        "-o",
        "--out",
        default=".",
        help="Output directory or .py file path",
    )
    mode_group = gen_parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--async",
        dest="is_async",
        action="store_true",
        help="Generate async client (default)",
    )
    mode_group.add_argument(
        "--sync",
        dest="is_async",
        action="store_false",
        help="Generate sync client",
    )
    gen_parser.set_defaults(is_async=True)
    gen_parser.add_argument(
        "-I",
        "--proto-path",
        dest="proto_paths",
        action="append",
        default=[],
        help="Additional proto import search path for --proto (repeatable)",
    )
    gen_parser.add_argument(
        "--strict-numbers",
        action="store_true",
        default=False,
        help="Require explicit ProtoField numbers on all model fields",
    )

    return parser


def _write_single_client(target_file: Path, source: str) -> list[Path]:
    target_file.parent.mkdir(parents=True, exist_ok=True)
    target_file.write_text(source)
    return [target_file]


def _handle_client_generate(
    args: argparse.Namespace, strict_override: bool | None
) -> list[Path]:
    if args.target and args.proto:
        raise ValueError("Specify either an app target or --proto, not both")
    if not args.target and not args.proto:
        raise ValueError("Must specify either an app target or --proto")

    out_path = Path(args.out)
    is_py_file = args.out.endswith(".py")

    if args.proto:
        source = ClientGenerator.from_proto(
            args.proto, proto_paths=args.proto_paths
        ).render(is_async=args.is_async)
        target_file = (
            out_path if is_py_file else out_path / f"{Path(args.proto).stem}_client.py"
        )
        return _write_single_client(target_file, source)

    app = load_app_target(args.target)
    if not is_py_file:
        return app.export_client(
            args.out, is_async=args.is_async, strict_field_numbers=strict_override
        )

    generated = app.generate_client(
        is_async=args.is_async, strict_field_numbers=strict_override
    )
    if len(generated) > 1:
        raise ValueError("App defines multiple proto files; pass a directory to -o")
    if not generated:
        raise ValueError("App defines no RPC services to generate a client for")
    return _write_single_client(out_path, next(iter(generated.values())))


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    strict_override: bool | None = (
        True if getattr(args, "strict_numbers", False) else None
    )

    try:
        if args.group == "proto" and args.proto_cmd == "export":
            app = load_app_target(args.target)
            paths = app.export_proto(args.out, strict_field_numbers=strict_override)
        elif args.group == "proto" and args.proto_cmd == "compile":
            app = load_app_target(args.target)
            paths = app.compile_proto(
                args.out,
                python_out=args.python_out,
                grpc_python_out=args.grpc_python_out,
                proto_paths=args.proto_paths,
                generate_mypy=args.mypy,
                strict_field_numbers=strict_override,
            )
        elif args.group == "client" and args.client_cmd == "generate":
            paths = _handle_client_generate(args, strict_override)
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
