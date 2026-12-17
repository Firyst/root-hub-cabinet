"""Shared input grammar. The host always checks it independently."""
import re
from uuid import UUID

RESERVED = frozenset("www admin api pve pve-api proxmox seafile mail smtp compute cabinet ns1 ns2 localhost".split())


def valid_name(name):
    return (isinstance(name, str) and 1 <= len(name) <= 63
            and re.fullmatch("[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", name) is not None
            and not name.startswith("xn--") and name not in RESERVED)


def valid_target(vmid, port):
    return (type(vmid) is int and 102 <= vmid <= 199
            and type(port) is int and 1 <= port <= 65535)


def canonical(value):
    return isinstance(value, str) and str(UUID(value)) == value


def validate(row):
    if not (isinstance(row, dict) and row.keys() == {"name", "vmid", "port", "uuid", "revision", "remove"}
            and valid_name(row["name"]) and (valid_target(row["vmid"], row["port"])
                or (type(row["vmid"]) is int and row["vmid"] == 101
                    and type(row["port"]) is int and 21000 <= row["port"] < 21100))
            and type(row["remove"]) is bool and canonical(row["uuid"]) and canonical(row["revision"])):
        raise ValueError("Invalid route")
