# -*- coding: utf-8 -*-
from __future__ import annotations

import base64
import importlib.util
import keyword
import re
import subprocess
import sys
import tempfile
import zlib
from collections.abc import Sequence
from pathlib import Path

from google.protobuf import descriptor_pb2, descriptor_pool
from google.protobuf.descriptor import (
    Descriptor,
    EnumDescriptor,
    FieldDescriptor,
    FileDescriptor,
    OneofDescriptor,
    ServiceDescriptor,
)

from fast_grpc.codec import (
    _FLOAT_FIELD_TYPES,
    _INT_FIELD_TYPES,
    _TIMESTAMP_FULL_NAME,
    _is_map_field,
    _is_real_oneof,
    _is_repeated_field,
)
from fast_grpc.descriptor import register_file_schema
from fast_grpc.schema import FileSchema
from fast_grpc.utils import camel_to_snake

_VALID_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_SCALAR_PY_TYPES: dict[int, tuple[str, str, str]] = {
    FieldDescriptor.TYPE_STRING: ("str", "str", '""'),
    FieldDescriptor.TYPE_BOOL: ("bool", "bool", "False"),
    FieldDescriptor.TYPE_BYTES: ("bytes", "bytes", 'b""'),
}


def _collect_file_descriptor_set(
    file_descriptor: FileDescriptor,
) -> descriptor_pb2.FileDescriptorSet:
    """Collect file_descriptor and all transitive dependencies in topological order."""
    fds = descriptor_pb2.FileDescriptorSet()
    seen: set[str] = set()

    def _visit(fd: FileDescriptor) -> None:
        if fd.name in seen:
            return
        seen.add(fd.name)
        for dep in fd.dependencies:
            _visit(dep)
        fdp = fds.file.add()
        fd.CopyToProto(fdp)

    _visit(file_descriptor)
    return fds


def _encode_descriptor_set(fds: descriptor_pb2.FileDescriptorSet) -> str:
    compressed = zlib.compress(fds.SerializeToString(), level=9)
    return base64.b64encode(compressed).decode("ascii")


def _safe_identifier(name: str) -> str:
    return f"{name}_" if keyword.iskeyword(name) else name


def _resolve_enum_members(
    enum_desc: EnumDescriptor, enum_class_name: str
) -> list[tuple[str, int]]:
    """Resolve safe Python enum member names preserving exact protobuf wire numbers."""
    prefix = f"{camel_to_snake(enum_class_name).upper()}_"
    values = list(enum_desc.values)
    raw_names = [_safe_identifier(v.name) for v in values]

    prelim: list[str] = []
    for v, raw in zip(values, raw_names):
        if v.name.startswith(prefix):
            stripped = v.name.removeprefix(prefix)
            if (
                stripped
                and _VALID_IDENT_RE.match(stripped)
                and not keyword.iskeyword(stripped)
            ):
                prelim.append(stripped)
                continue
        prelim.append(raw)

    counts: dict[str, int] = {}
    for name in prelim:
        counts[name] = counts.get(name, 0) + 1

    resolved: list[tuple[str, int]] = []
    used: set[str] = set()
    for idx, (v, raw, cand) in enumerate(zip(values, raw_names, prelim)):
        chosen = cand
        if cand != raw:
            collides_raw = any(
                other_raw == cand for j, other_raw in enumerate(raw_names) if j != idx
            )
            if counts[cand] > 1 or collides_raw:
                chosen = raw
        while chosen in used:
            chosen = f"{chosen}_"
        used.add(chosen)
        resolved.append((chosen, v.number))
    return resolved


def _locate_target_file_descriptor(
    pool: descriptor_pool.DescriptorPool,
    fds: descriptor_pb2.FileDescriptorSet,
    proto: Path,
    includes: Sequence[str],
) -> FileDescriptor:
    proto_resolved = proto.resolve()
    candidates: list[str] = []
    for inc in includes:
        try:
            candidates.append(
                proto_resolved.relative_to(Path(inc).resolve()).as_posix()
            )
        except ValueError:
            pass
    candidates.append(proto.as_posix().lstrip("./"))
    candidates.append(proto.name)

    file_names = [fdp.name for fdp in fds.file]
    for cand in candidates:
        if cand in file_names:
            return pool.FindFileByName(cand)

    for fdp_name in reversed(file_names):
        if fdp_name == proto.name or fdp_name.endswith(f"/{proto.name}"):
            return pool.FindFileByName(fdp_name)

    raise RuntimeError(
        f"Could not locate compiled descriptor for '{proto}' in FileDescriptorSet"
    )


class ClientGenerator:
    """Deterministic single-file self-contained Python gRPC client generator."""

    def __init__(
        self,
        file_descriptor: FileDescriptor,
        *,
        file_descriptor_set: descriptor_pb2.FileDescriptorSet | None = None,
    ) -> None:
        self.file_descriptor = file_descriptor
        self.file_descriptor_set = (
            file_descriptor_set
            if file_descriptor_set is not None
            else _collect_file_descriptor_set(file_descriptor)
        )

    @classmethod
    def from_file_descriptor(
        cls,
        file_descriptor: FileDescriptor,
        *,
        file_descriptor_set: descriptor_pb2.FileDescriptorSet | None = None,
    ) -> "ClientGenerator":
        return cls(file_descriptor, file_descriptor_set=file_descriptor_set)

    @classmethod
    def from_file_schema(cls, file_schema: FileSchema) -> "ClientGenerator":
        pool = descriptor_pool.DescriptorPool()
        fd = register_file_schema(pool, file_schema)
        return cls.from_file_descriptor(fd)

    @classmethod
    def from_proto(
        cls,
        proto_path: str | Path,
        *,
        proto_paths: Sequence[str | Path] = (),
    ) -> "ClientGenerator":
        if importlib.util.find_spec("grpc_tools") is None:
            raise ImportError(
                "Compiling proto files requires grpcio-tools. "
                "Install it with: pip install 'python-fast-grpc[tools]'"
            )

        proto = Path(proto_path)
        if not proto.is_file():
            raise FileNotFoundError(f"Proto file '{proto}' not found")

        raw_includes = [str(p) for p in proto_paths]
        raw_includes.append(str(proto.parent))
        if not proto.is_absolute():
            raw_includes.append(".")
        deduped_includes = list(dict.fromkeys(raw_includes))

        with tempfile.TemporaryDirectory() as tmp_dir:
            desc_out = Path(tmp_dir) / "descriptor_set.pb"
            cmd = [
                sys.executable,
                "-m",
                "grpc_tools.protoc",
                "--include_imports",
                f"--descriptor_set_out={desc_out}",
                *(f"-I{inc}" for inc in deduped_includes),
                str(proto),
            ]
            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode != 0:
                stderr = result.stderr.strip()
                raise RuntimeError(
                    f"Protobuf compilation failed: {stderr}"
                    if stderr
                    else "Protobuf compilation failed"
                )
            fds = descriptor_pb2.FileDescriptorSet.FromString(desc_out.read_bytes())

        pool = descriptor_pool.DescriptorPool()
        for fdp in fds.file:
            try:
                pool.FindFileByName(fdp.name)
            except KeyError:
                pool.AddSerializedFile(fdp.SerializeToString())

        target_fd = _locate_target_file_descriptor(pool, fds, proto, deduped_includes)
        return cls.from_file_descriptor(target_fd, file_descriptor_set=fds)

    def _allocate_class_name(self, full_name: str, used_names: set[str]) -> str:
        package = self.file_descriptor.package
        prefix = f"{package}." if package else ""
        rel = (
            full_name.removeprefix(prefix)
            if prefix and full_name.startswith(prefix)
            else full_name
        )
        candidate = _safe_identifier("_".join(rel.split(".")))
        if candidate in used_names:
            candidate = _safe_identifier("_".join(full_name.split(".")))
        base = candidate
        idx = 2
        while candidate in used_names:
            candidate = f"{base}_{idx}"
            idx += 1
        used_names.add(candidate)
        return candidate

    def _collect_types(
        self, services: Sequence[ServiceDescriptor]
    ) -> tuple[
        list[EnumDescriptor],
        list[Descriptor],
        list[Descriptor],
        dict[str, str],
        dict[str, str],
    ]:
        visited_msgs: set[str] = set()
        visited_enums: set[str] = set()
        ordered_msgs: list[Descriptor] = []
        ordered_enums: list[EnumDescriptor] = []
        rpc_msgs: list[Descriptor] = []
        seen_rpc_msgs: set[str] = set()

        def _visit_enum(enum_desc: EnumDescriptor) -> None:
            if enum_desc.full_name in visited_enums:
                return
            visited_enums.add(enum_desc.full_name)
            ordered_enums.append(enum_desc)

        def _visit_message(desc: Descriptor) -> None:
            if desc.full_name == _TIMESTAMP_FULL_NAME or desc.GetOptions().map_entry:
                return
            if desc.full_name in visited_msgs:
                return
            visited_msgs.add(desc.full_name)
            for field in desc.fields:
                if field.type == FieldDescriptor.TYPE_MESSAGE and field.message_type:
                    if _is_map_field(field):
                        val_field = field.message_type.fields_by_name["value"]
                        if (
                            val_field.type == FieldDescriptor.TYPE_MESSAGE
                            and val_field.message_type
                        ):
                            _visit_message(val_field.message_type)
                        elif (
                            val_field.type == FieldDescriptor.TYPE_ENUM
                            and val_field.enum_type
                        ):
                            _visit_enum(val_field.enum_type)
                    else:
                        _visit_message(field.message_type)
                elif field.type == FieldDescriptor.TYPE_ENUM and field.enum_type:
                    _visit_enum(field.enum_type)
            ordered_msgs.append(desc)

        for service in services:
            for method in service.methods_by_name.values():
                for msg_desc in (method.input_type, method.output_type):
                    if msg_desc.full_name not in seen_rpc_msgs:
                        seen_rpc_msgs.add(msg_desc.full_name)
                        rpc_msgs.append(msg_desc)
                    _visit_message(msg_desc)

        used_names: set[str] = set()
        enum_name_map: dict[str, str] = {}
        msg_name_map: dict[str, str] = {}
        for enum_desc in ordered_enums:
            enum_name_map[enum_desc.full_name] = self._allocate_class_name(
                enum_desc.full_name, used_names
            )
        for msg_desc in ordered_msgs:
            msg_name_map[msg_desc.full_name] = self._allocate_class_name(
                msg_desc.full_name, used_names
            )

        return ordered_enums, ordered_msgs, rpc_msgs, enum_name_map, msg_name_map

    def render(self, *, is_async: bool = True) -> str:
        """Render a standalone, self-contained single-file Python gRPC client."""
        services = list(self.file_descriptor.services_by_name.values())
        (
            ordered_enums,
            ordered_msgs,
            rpc_msgs,
            enum_name_map,
            msg_name_map,
        ) = self._collect_types(services)

        enum_members_map: dict[str, list[tuple[str, int]]] = {
            e.full_name: _resolve_enum_members(e, enum_name_map[e.full_name])
            for e in ordered_enums
        }

        uses_datetime = False
        uses_field = False

        def _field_type_spec(field: FieldDescriptor) -> tuple[str, str, str | None]:
            nonlocal uses_datetime
            if field.type == FieldDescriptor.TYPE_MESSAGE and field.message_type:
                if field.message_type.full_name == _TIMESTAMP_FULL_NAME:
                    uses_datetime = True
                    return ("datetime", "datetime", None)
                cls_name = msg_name_map[field.message_type.full_name]
                return (cls_name, f"message:{field.message_type.full_name}", None)
            if field.type == FieldDescriptor.TYPE_ENUM and field.enum_type:
                enum_cls = enum_name_map[field.enum_type.full_name]
                members = enum_members_map[field.enum_type.full_name]
                zero_member = next((name for name, num in members if num == 0), None)
                default_expr = f"{enum_cls}.{zero_member}" if zero_member else None
                return (enum_cls, f"enum:{field.enum_type.full_name}", default_expr)
            if field.type in _SCALAR_PY_TYPES:
                return _SCALAR_PY_TYPES[field.type]
            if field.type in _FLOAT_FIELD_TYPES:
                return ("float", "float", "0.0")
            if field.type in _INT_FIELD_TYPES:
                return ("int", "int", "0")
            raise ValueError(
                f"Unsupported protobuf field type {field.type} on '{field.full_name}'"
            )

        def _render_oneof(oneof: OneofDescriptor) -> list[str]:
            specs = [
                (_safe_identifier(bf.name), *_field_type_spec(bf))
                for bf in oneof.fields
            ]
            kinds = [kind for _, _, kind, _ in specs]
            if len(set(kinds)) == len(kinds):
                union_expr = " | ".join(py_type for _, py_type, _, _ in specs)
                return [
                    f"    {_safe_identifier(oneof.name)}: {union_expr} | None = None"
                ]
            return [
                f"    {fname}: {py_type} | None = None"
                for fname, py_type, _, _ in specs
            ]

        def _render_regular_field(field: FieldDescriptor) -> str:
            nonlocal uses_field
            fname = _safe_identifier(field.name)
            if _is_map_field(field):
                assert field.message_type is not None
                key_type, _, _ = _field_type_spec(
                    field.message_type.fields_by_name["key"]
                )
                val_type, _, _ = _field_type_spec(
                    field.message_type.fields_by_name["value"]
                )
                uses_field = True
                return f"    {fname}: dict[{key_type}, {val_type}] = Field(default_factory=dict)"
            if _is_repeated_field(field):
                elem_type, _, _ = _field_type_spec(field)
                uses_field = True
                return f"    {fname}: list[{elem_type}] = Field(default_factory=list)"
            py_type, _, default_expr = _field_type_spec(field)
            if (
                field.has_presence
                or getattr(field, "proto3_optional", False)
                or field.type == FieldDescriptor.TYPE_MESSAGE
            ):
                return f"    {fname}: {py_type} | None = None"
            if default_expr is not None:
                return f"    {fname}: {py_type} = {default_expr}"
            return f"    {fname}: {py_type}"

        enum_blocks: list[str] = []
        for enum_desc in ordered_enums:
            enum_cls = enum_name_map[enum_desc.full_name]
            lines = [f"class {enum_cls}(IntEnum):"]
            for member_name, number in enum_members_map[enum_desc.full_name]:
                lines.append(f"    {member_name} = {number}")
            enum_blocks.append("\n".join(lines))

        model_blocks: list[str] = []
        for msg_desc in ordered_msgs:
            msg_cls = msg_name_map[msg_desc.full_name]
            body_lines: list[str] = []
            emitted_oneofs: set[str] = set()
            for field in msg_desc.fields:
                oneof = field.containing_oneof
                if oneof is not None and _is_real_oneof(oneof):
                    if oneof.name not in emitted_oneofs:
                        emitted_oneofs.add(oneof.name)
                        body_lines.extend(_render_oneof(oneof))
                    continue
                body_lines.append(_render_regular_field(field))
            if not body_lines:
                body_lines.append("    pass")
            model_blocks.append(
                "\n".join([f"class {msg_cls}(BaseModel):", *body_lines])
            )

        collections_imports: set[str] = set()
        uses_client_base = bool(services)
        for service in services:
            for method in service.methods_by_name.values():
                collections_imports.add("Sequence")
                if method.client_streaming:
                    collections_imports.add("Iterable")
                    if is_async:
                        collections_imports.add("AsyncIterable")
                if method.server_streaming:
                    collections_imports.add("AsyncIterator" if is_async else "Iterator")

        def _msg_type_ref(desc: Descriptor) -> str:
            if desc.full_name == _TIMESTAMP_FULL_NAME:
                return "datetime"
            return msg_name_map[desc.full_name]

        def _msg_const_name(desc: Descriptor) -> str:
            if desc.full_name in msg_name_map:
                return f"_MSG_{msg_name_map[desc.full_name]}"
            safe = _safe_identifier("_".join(desc.full_name.split(".")))
            return f"_MSG_{safe}"

        service_blocks: list[str] = []
        for service in services:
            base_cls = "BaseAsyncClient" if is_async else "BaseSyncClient"
            svc_cls = f"{service.name}Client"
            svc_lines = [f"class {svc_cls}({base_cls}):"]
            methods = list(service.methods_by_name.values())
            if not methods:
                svc_lines.append("    pass")
            for method in methods:
                m_name = _safe_identifier(method.name)
                req_type = _msg_type_ref(method.input_type)
                resp_type = _msg_type_ref(method.output_type)
                req_pb = _msg_const_name(method.input_type)
                resp_pb = _msg_const_name(method.output_type)
                grpc_path = f"/{service.full_name}/{method.name}"
                md_type = "Sequence[tuple[str, str | bytes]] | None = None"

                if method.client_streaming:
                    req_param = (
                        f"requests: AsyncIterable[{req_type}] | Iterable[{req_type}]"
                        if is_async
                        else f"requests: Iterable[{req_type}]"
                    )
                else:
                    req_param = f"request: {req_type}"

                if is_async:
                    ret_type = (
                        f"AsyncIterator[{resp_type}]"
                        if method.server_streaming
                        else resp_type
                    )
                    svc_lines.append(
                        f"    async def {m_name}(\n"
                        f"        self,\n"
                        f"        {req_param},\n"
                        f"        *,\n"
                        f"        timeout: float | None = None,\n"
                        f"        metadata: {md_type},\n"
                        f"    ) -> {ret_type}:"
                    )
                    if method.client_streaming and method.server_streaming:
                        svc_lines.extend(
                            [
                                "        async for item in self._stream_stream(",
                                f'            "{grpc_path}",',
                                "            requests,",
                                f"            {req_pb},",
                                f"            {resp_pb},",
                                f"            {resp_type},",
                                "            timeout=timeout,",
                                "            metadata=metadata,",
                                "        ):",
                                "            yield item",
                            ]
                        )
                    elif method.client_streaming:
                        svc_lines.extend(
                            [
                                "        return await self._stream_unary(",
                                f'            "{grpc_path}",',
                                "            requests,",
                                f"            {req_pb},",
                                f"            {resp_pb},",
                                f"            {resp_type},",
                                "            timeout=timeout,",
                                "            metadata=metadata,",
                                "        )",
                            ]
                        )
                    elif method.server_streaming:
                        svc_lines.extend(
                            [
                                "        async for item in self._unary_stream(",
                                f'            "{grpc_path}",',
                                "            request,",
                                f"            {req_pb},",
                                f"            {resp_pb},",
                                f"            {resp_type},",
                                "            timeout=timeout,",
                                "            metadata=metadata,",
                                "        ):",
                                "            yield item",
                            ]
                        )
                    else:
                        svc_lines.extend(
                            [
                                "        return await self._unary_unary(",
                                f'            "{grpc_path}",',
                                "            request,",
                                f"            {req_pb},",
                                f"            {resp_pb},",
                                f"            {resp_type},",
                                "            timeout=timeout,",
                                "            metadata=metadata,",
                                "        )",
                            ]
                        )
                else:
                    ret_type = (
                        f"Iterator[{resp_type}]"
                        if method.server_streaming
                        else resp_type
                    )
                    svc_lines.append(
                        f"    def {m_name}(\n"
                        f"        self,\n"
                        f"        {req_param},\n"
                        f"        *,\n"
                        f"        timeout: float | None = None,\n"
                        f"        metadata: {md_type},\n"
                        f"    ) -> {ret_type}:"
                    )
                    if method.client_streaming and method.server_streaming:
                        svc_lines.extend(
                            [
                                "        yield from self._stream_stream(",
                                f'            "{grpc_path}",',
                                "            requests,",
                                f"            {req_pb},",
                                f"            {resp_pb},",
                                f"            {resp_type},",
                                "            timeout=timeout,",
                                "            metadata=metadata,",
                                "        )",
                            ]
                        )
                    elif method.client_streaming:
                        svc_lines.extend(
                            [
                                "        return self._stream_unary(",
                                f'            "{grpc_path}",',
                                "            requests,",
                                f"            {req_pb},",
                                f"            {resp_pb},",
                                f"            {resp_type},",
                                "            timeout=timeout,",
                                "            metadata=metadata,",
                                "        )",
                            ]
                        )
                    elif method.server_streaming:
                        svc_lines.extend(
                            [
                                "        yield from self._unary_stream(",
                                f'            "{grpc_path}",',
                                "            request,",
                                f"            {req_pb},",
                                f"            {resp_pb},",
                                f"            {resp_type},",
                                "            timeout=timeout,",
                                "            metadata=metadata,",
                                "        )",
                            ]
                        )
                    else:
                        svc_lines.extend(
                            [
                                "        return self._unary_unary(",
                                f'            "{grpc_path}",',
                                "            request,",
                                f"            {req_pb},",
                                f"            {resp_pb},",
                                f"            {resp_type},",
                                "            timeout=timeout,",
                                "            metadata=metadata,",
                                "        )",
                            ]
                        )
                svc_lines.append("")
            if svc_lines[-1] == "":
                svc_lines.pop()
            service_blocks.append("\n".join(svc_lines))

        # Assemble imports in ruff-clean groups (future -> stdlib -> third-party -> first-party)
        import_groups: list[list[str]] = [["from __future__ import annotations"]]

        stdlib_imports: list[str] = []
        if collections_imports:
            joined = ", ".join(sorted(collections_imports))
            stdlib_imports.append(f"from collections.abc import {joined}")
        if uses_datetime:
            stdlib_imports.append("from datetime import datetime")
        if ordered_enums:
            stdlib_imports.append("from enum import IntEnum")
        if stdlib_imports:
            import_groups.append(stdlib_imports)

        third_party_imports: list[str] = []
        uses_msg_lookup = bool(rpc_msgs)
        if uses_msg_lookup:
            third_party_imports.append("from google.protobuf import message_factory")
            third_party_imports.append("from google.protobuf.message import Message")
        if ordered_msgs:
            if uses_field:
                third_party_imports.append("from pydantic import BaseModel, Field")
            else:
                third_party_imports.append("from pydantic import BaseModel")
        if third_party_imports:
            import_groups.append(third_party_imports)

        client_imports = ["load_descriptor_pool"]
        if uses_client_base:
            client_imports.insert(
                0, "BaseAsyncClient" if is_async else "BaseSyncClient"
            )
        import_groups.append(
            [f"from fast_grpc.client import {', '.join(sorted(client_imports))}"]
        )

        sections: list[str] = ["\n\n".join("\n".join(group) for group in import_groups)]

        encoded = _encode_descriptor_set(self.file_descriptor_set)
        chunks = [encoded[i : i + 76] for i in range(0, len(encoded), 76)] or [""]
        desc_lines = ["_ENCODED_DESCRIPTOR_SET = ("]
        for chunk in chunks:
            desc_lines.append(f'    "{chunk}"')
        desc_lines.append(")")
        desc_lines.append(
            "_DESCRIPTOR_POOL = load_descriptor_pool(_ENCODED_DESCRIPTOR_SET)"
        )
        sections.append("\n".join(desc_lines))

        if uses_msg_lookup:
            sections.append(
                "\n".join(
                    [
                        "def _get_message_class(full_name: str) -> type[Message]:",
                        "    return message_factory.GetMessageClass(",
                        "        _DESCRIPTOR_POOL.FindMessageTypeByName(full_name)",
                        "    )",
                    ]
                )
            )
            msg_consts = [
                f'{_msg_const_name(desc)} = _get_message_class("{desc.full_name}")'
                for desc in rpc_msgs
            ]
            sections.append("\n".join(msg_consts))

        sections.extend(enum_blocks)
        sections.extend(model_blocks)

        if ordered_msgs:
            rebuild_lines = [
                f"{msg_name_map[desc.full_name]}.model_rebuild()"
                for desc in ordered_msgs
            ]
            sections.append("\n".join(rebuild_lines))

        sections.extend(service_blocks)

        return "\n\n\n".join(sections) + "\n"
