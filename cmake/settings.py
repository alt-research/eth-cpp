"""Embed the three c-kzg setup arrays in the native client."""
from pathlib import Path
import sys

folder, out = map(Path, sys.argv[1:])
with out.open("w") as result:
    for name, size in (("g1_monomial", 4096 * 48), ("g1_lagrange", 4096 * 48), ("g2_monomial", 65 * 96)):
        data = (folder / (name + "_bytes.bin")).read_bytes()
        if len(data) != size:
            raise ValueError(f"unexpected {name} setup length")
        result.write(f"constexpr uint8_t {name}[] = {{\n")
        for i in range(0, len(data), 32):
            result.write("    " + ",".join(map(str, data[i:i + 32])) + ",\n")
        result.write("};\n")
