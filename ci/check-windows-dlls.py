"""Check that Windows builds of the module load no Visual C++ runtime DLLs, and that wheels bundle no DLLs.

CMakeLists.txt links the C++ runtime into the module (the "hybrid CRT"), so the module should import only Python,
the Universal CRT (api-ms-win-crt-*) and Windows' own DLLs. Give it wheels, or .pyd files; it needs pefile.
"""

import re
import sys
import zipfile

import pefile

# Visual C++ runtime DLLs, which Windows doesn't ship
VC_RUNTIME = re.compile(r"^(msvcp|vcruntime|concrt|vccorlib|vcomp)\d", re.IGNORECASE)


def imports(name, data):
    pe = pefile.PE(data=data, fast_load=True)
    pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_IMPORT"]])
    dlls = sorted(entry.dll.decode() for entry in getattr(pe, "DIRECTORY_ENTRY_IMPORT", []))
    print(f"{name} imports: {', '.join(dlls)}")
    return [dll for dll in dlls if VC_RUNTIME.match(dll)]


def main(paths):
    problems = []
    modules = 0
    for path in paths:
        if path.endswith(".whl"):
            with zipfile.ZipFile(path) as wheel:
                for member in wheel.namelist():
                    if member.lower().endswith(".dll"):
                        problems.append(f"{path} bundles {member}")
                    elif member.lower().endswith(".pyd"):
                        modules += 1
                        problems += [f"{path}: {member} imports {dll}" for dll in imports(member, wheel.read(member))]
        else:
            modules += 1
            with open(path, "rb") as f:
                problems += [f"{path} imports {dll}" for dll in imports(path, f.read())]
    if not modules:
        problems.append("no modules found in " + " ".join(paths))
    for problem in problems:
        print(f"::error::{problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
