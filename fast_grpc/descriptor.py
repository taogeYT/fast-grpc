# -*- coding: utf-8 -*-
import importlib

from google.protobuf import descriptor_pb2, descriptor_pool
from google.protobuf.descriptor import FileDescriptor

from fast_grpc.schema import FieldSchema, FileSchema, MessageSchema
from fast_grpc.utils import snake_to_camel

_FDP = descriptor_pb2.FieldDescriptorProto

_SCALAR_TYPE_MAP: dict[str, descriptor_pb2.FieldDescriptorProto.Type.ValueType] = {
    "double": _FDP.TYPE_DOUBLE,
    "float": _FDP.TYPE_FLOAT,
    "int64": _FDP.TYPE_INT64,
    "uint64": _FDP.TYPE_UINT64,
    "int32": _FDP.TYPE_INT32,
    "fixed64": _FDP.TYPE_FIXED64,
    "fixed32": _FDP.TYPE_FIXED32,
    "bool": _FDP.TYPE_BOOL,
    "string": _FDP.TYPE_STRING,
    "bytes": _FDP.TYPE_BYTES,
    "uint32": _FDP.TYPE_UINT32,
    "sfixed32": _FDP.TYPE_SFIXED32,
    "sfixed64": _FDP.TYPE_SFIXED64,
    "sint32": _FDP.TYPE_SINT32,
    "sint64": _FDP.TYPE_SINT64,
}

_WELL_KNOWN_MODULES: dict[str, str] = {
    "google/protobuf/timestamp.proto": "google.protobuf.timestamp_pb2",
    "google/protobuf/duration.proto": "google.protobuf.duration_pb2",
    "google/protobuf/empty.proto": "google.protobuf.empty_pb2",
    "google/protobuf/struct.proto": "google.protobuf.struct_pb2",
    "google/protobuf/any.proto": "google.protobuf.any_pb2",
    "google/protobuf/wrappers.proto": "google.protobuf.wrappers_pb2",
    "google/protobuf/field_mask.proto": "google.protobuf.field_mask_pb2",
}


def _qualify_type_name(proto_type: str, package: str) -> str:
    if "." in proto_type:
        return proto_type if proto_type.startswith(".") else f".{proto_type}"
    return f".{package}.{proto_type}" if package else f".{proto_type}"


def _set_field_type(
    fp: descriptor_pb2.FieldDescriptorProto,
    kind: str,
    proto_type: str,
    package: str,
) -> None:
    if kind == "scalar":
        if proto_type not in _SCALAR_TYPE_MAP:
            raise ValueError(f"Unsupported protobuf scalar type '{proto_type}'")
        fp.type = _SCALAR_TYPE_MAP[proto_type]
    elif kind == "enum":
        fp.type = _FDP.TYPE_ENUM
        fp.type_name = _qualify_type_name(proto_type, package)
    else:
        fp.type = _FDP.TYPE_MESSAGE
        fp.type_name = _qualify_type_name(proto_type, package)


def _add_map_field(
    mdp: descriptor_pb2.DescriptorProto,
    msg_name: str,
    field: FieldSchema,
    package: str,
) -> None:
    assert field.map_key_type is not None
    assert field.map_value_kind is not None
    assert field.map_value_type is not None

    entry_name = f"{snake_to_camel(field.name)}Entry"
    entry_dp = mdp.nested_type.add()
    entry_dp.name = entry_name
    entry_dp.options.map_entry = True

    key_fp = entry_dp.field.add()
    key_fp.name = "key"
    key_fp.number = 1
    key_fp.label = _FDP.LABEL_OPTIONAL
    _set_field_type(key_fp, "scalar", field.map_key_type, package)

    val_fp = entry_dp.field.add()
    val_fp.name = "value"
    val_fp.number = 2
    val_fp.label = _FDP.LABEL_OPTIONAL
    _set_field_type(val_fp, field.map_value_kind, field.map_value_type, package)

    fp = mdp.field.add()
    fp.name = field.name
    fp.number = field.number
    fp.label = _FDP.LABEL_REPEATED
    fp.type = _FDP.TYPE_MESSAGE
    fp.type_name = (
        f".{package}.{msg_name}.{entry_name}"
        if package
        else f".{msg_name}.{entry_name}"
    )


def _populate_message_descriptor(
    mdp: descriptor_pb2.DescriptorProto,
    msg: MessageSchema,
    package: str,
) -> None:
    mdp.name = msg.name

    for entry in msg.reserved_numbers:
        rr = mdp.reserved_range.add()
        if isinstance(entry, int):
            rr.start = entry
            rr.end = entry + 1
        else:
            rr.start = entry[0]
            rr.end = entry[1] + 1

    for r_name in msg.reserved_names:
        mdp.reserved_name.append(r_name)

    # Real oneof declarations MUST precede synthetic proto3_optional oneofs.
    for oneof_schema in msg.oneofs:
        oneof_index = len(mdp.oneof_decl)
        odp = mdp.oneof_decl.add()
        odp.name = oneof_schema.name
        for field in oneof_schema.fields:
            fp = mdp.field.add()
            fp.name = field.name
            fp.number = field.number
            fp.label = _FDP.LABEL_OPTIONAL
            fp.oneof_index = oneof_index
            assert field.kind in ("scalar", "message", "enum")
            _set_field_type(fp, field.kind, field.proto_type, package)

    for field in msg.fields:
        if field.kind == "map":
            _add_map_field(mdp, msg.name, field, package)
            continue

        fp = mdp.field.add()
        fp.name = field.name
        fp.number = field.number
        if field.kind == "repeated":
            assert field.element_kind is not None
            fp.label = _FDP.LABEL_REPEATED
            _set_field_type(fp, field.element_kind, field.proto_type, package)
        else:
            assert field.kind in ("scalar", "message", "enum")
            fp.label = _FDP.LABEL_OPTIONAL
            _set_field_type(fp, field.kind, field.proto_type, package)
            if field.optional:
                syn_index = len(mdp.oneof_decl)
                syn_odp = mdp.oneof_decl.add()
                syn_odp.name = f"_{field.name}"
                fp.proto3_optional = True
                fp.oneof_index = syn_index


def build_file_descriptor_proto(
    schema: FileSchema,
) -> descriptor_pb2.FileDescriptorProto:
    """Compile a FileSchema IR into an in-memory FileDescriptorProto."""
    fdp = descriptor_pb2.FileDescriptorProto()
    fdp.syntax = "proto3"
    fdp.name = schema.name
    if schema.package:
        fdp.package = schema.package

    for dep in schema.dependencies:
        fdp.dependency.append(dep)

    for enum_schema in schema.enums.values():
        edp = fdp.enum_type.add()
        edp.name = enum_schema.name
        for val in enum_schema.values:
            ev = edp.value.add()
            ev.name = val.name
            ev.number = val.number

    for msg_schema in schema.messages.values():
        mdp = fdp.message_type.add()
        _populate_message_descriptor(mdp, msg_schema, schema.package)

    for svc_schema in schema.services:
        sdp = fdp.service.add()
        sdp.name = svc_schema.name
        for m in svc_schema.methods:
            mp = sdp.method.add()
            mp.name = m.name
            mp.input_type = _qualify_type_name(m.input_type, schema.package)
            mp.output_type = _qualify_type_name(m.output_type, schema.package)
            mp.client_streaming = m.client_streaming
            mp.server_streaming = m.server_streaming

    return fdp


def seed_file_descriptor(
    pool: descriptor_pool.DescriptorPool,
    file_descriptor: FileDescriptor,
) -> None:
    """Recursively copy file_descriptor and its transitive dependencies into pool (idempotent)."""
    try:
        pool.FindFileByName(file_descriptor.name)
        return
    except KeyError:
        pass

    for dep in file_descriptor.dependencies:
        seed_file_descriptor(pool, dep)

    fdp = descriptor_pb2.FileDescriptorProto()
    file_descriptor.CopyToProto(fdp)
    pool.AddSerializedFile(fdp.SerializeToString())


def register_file_schema(
    pool: descriptor_pool.DescriptorPool,
    schema: FileSchema,
) -> FileDescriptor:
    """Seed external dependencies (WKTs / Default pool) and register schema into pool."""
    default_pool = descriptor_pool.Default()
    for dep_name in schema.dependencies:
        try:
            pool.FindFileByName(dep_name)
            continue
        except KeyError:
            pass

        wkt_module = _WELL_KNOWN_MODULES.get(dep_name)
        if wkt_module is not None:
            mod = importlib.import_module(wkt_module)
            seed_file_descriptor(pool, mod.DESCRIPTOR)
            continue

        try:
            default_fd = default_pool.FindFileByName(dep_name)
        except KeyError as exc:
            raise ValueError(
                f"Unknown proto dependency '{dep_name}' for '{schema.name}'. "
                "Pre-import its *_pb2 module or register it in the DescriptorPool."
            ) from exc
        seed_file_descriptor(pool, default_fd)

    fdp = build_file_descriptor_proto(schema)
    return pool.AddSerializedFile(fdp.SerializeToString())
