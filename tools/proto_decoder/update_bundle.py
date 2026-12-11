"""Refresh the bundled descriptors from the highest numbered Hotstar Go modules."""

from __future__ import annotations

import re
import json
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE_DIR = Path(__file__).resolve().parent
OUTPUT = ROOT / "src/integrations/proto_descriptor_set.bin"
MODULES = (
    "github.com/hotstar/hs-core-api-go",
    "github.com/hotstar/hs-core-ui-models-go",
)


def run(*args: str, cwd: Path = MODULE_DIR, **kwargs) -> str:
    return subprocess.check_output(args, cwd=cwd, text=True, **kwargs)


def highest_numbered_version(module: str) -> str:
    versions = run("go", "list", "-m", "-versions", module).split()[1:]
    numbered = [version for version in versions if re.fullmatch(r"v0\.0\.\d+", version)]
    if not numbered:
        raise RuntimeError(f"No numbered v0.0.N releases found for {module}")
    return max(numbered, key=lambda value: int(value.rsplit(".", 1)[1]))


def main() -> None:
    versions = {}
    for module in MODULES:
        version = highest_numbered_version(module)
        versions[module.rsplit("/", 1)[-1]] = version
        run("go", "mod", "edit", f"-require={module}@{version}")
        print(f"{module} {version}")
    run("go", "mod", "download")
    packages = run("go", "list", *[f"{module}/..." for module in MODULES]).splitlines()
    imports = "\n".join(f'\t_ "{package}"' for package in packages)
    source = f"""package main

import (
    "os"
    "sort"
    "google.golang.org/protobuf/proto"
    "google.golang.org/protobuf/reflect/protodesc"
    "google.golang.org/protobuf/reflect/protoreflect"
    "google.golang.org/protobuf/reflect/protoregistry"
    "google.golang.org/protobuf/types/descriptorpb"
{imports}
)

func main() {{
    set := &descriptorpb.FileDescriptorSet{{}}
    protoregistry.GlobalFiles.RangeFiles(func(file protoreflect.FileDescriptor) bool {{
        set.File = append(set.File, protodesc.ToFileDescriptorProto(file))
        return true
    }})
    sort.Slice(set.File, func(i, j int) bool {{ return set.File[i].GetName() < set.File[j].GetName() }})
    encoded, err := proto.Marshal(set)
    if err != nil {{ panic(err) }}
    if _, err := os.Stdout.Write(encoded); err != nil {{ panic(err) }}
}}
"""
    with tempfile.TemporaryDirectory(
        prefix="proto-descriptor-export-", dir=MODULE_DIR
    ) as temp:
        source_file = Path(temp) / "main.go"
        source_file.write_text(source)
        descriptor_set = subprocess.check_output(
            ["go", "run", source_file.as_posix()],
            cwd=MODULE_DIR,
            stderr=subprocess.PIPE,
        )
    OUTPUT.write_bytes(descriptor_set)
    OUTPUT.with_suffix(".json").write_text(json.dumps(versions, indent=2) + "\n")
    print(f"Wrote {OUTPUT.relative_to(ROOT)} ({OUTPUT.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
