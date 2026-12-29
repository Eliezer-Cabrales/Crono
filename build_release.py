"""Script auxiliar para compilar una nueva versión de Rahab y generar version.json.

Uso:
    python build_release.py 2.2.0 "Descripción de cambios"
    python build_release.py   (compila usando la versión actual de version.py)
"""

import json
import os
import re
import shutil
import subprocess
import sys

from updater import compute_sha256
from version import APP_VERSION


def update_version_py(new_version: str) -> None:
    with open("version.py", "r", encoding="utf-8") as f:
        content = f.read()
    updated = re.sub(
        r'APP_VERSION\s*=\s*"[^"]+"',
        f'APP_VERSION = "{new_version}"',
        content,
    )
    with open("version.py", "w", encoding="utf-8") as f:
        f.write(updated)


def write_windows_version_info(version_str: str, output_path: str = "version_info.txt") -> None:
    """Genera metadatos PE de Windows para reducir falsos positivos y mostrar propiedades limpias."""
    parts = [int(p) for p in re.findall(r"\d+", version_str)[:4]]
    while len(parts) < 4:
        parts.append(0)
    ver_tuple = tuple(parts)
    ver_dotted = ".".join(str(p) for p in parts)

    content = f"""VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={ver_tuple},
    prodvers={ver_tuple},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo(
      [
        StringTable(
          '0C0A04B0',
          [
            StringStruct('CompanyName', 'Salón del Reino de Chiclana de la Frontera'),
            StringStruct('FileDescription', 'Rahab - Cronómetro de Reuniones'),
            StringStruct('FileVersion', '{ver_dotted}'),
            StringStruct('InternalName', 'Rahab'),
            StringStruct('OriginalFilename', 'rahab.exe'),
            StringStruct('ProductName', 'Rahab'),
            StringStruct('ProductVersion', '{version_str}')
          ]
        )
      ]
    ),
    VarFileInfo([VarStruct('Translation', [0x0C0A, 1200])])
  ]
)
"""
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(content)


def main() -> None:
    version_str = sys.argv[1].lstrip("vV") if len(sys.argv) >= 2 else APP_VERSION
    notes = sys.argv[2] if len(sys.argv) >= 3 else f"Versión {version_str}"

    if not re.fullmatch(r"\d+(\.\d+){1,3}", version_str):
        print(f"Versión inválida: {version_str}. Usa formato semver como 2.2.0.")
        sys.exit(1)

    update_version_py(version_str)
    version_info_path = "version_info.txt"
    write_windows_version_info(version_str, version_info_path)
    print(f"Compilando Rahab v{version_str}...")

    try:
        result = subprocess.run(
            [sys.executable, "-m", "PyInstaller", "--clean", "--noconfirm", "main.spec"],
            check=False,
        )
    finally:
        if os.path.exists(version_info_path):
            try:
                os.remove(version_info_path)
            except OSError:
                pass

    if result.returncode != 0:
        print("Error al compilar con PyInstaller.")
        sys.exit(result.returncode)

    dist_exe = os.path.join("dist", "main.exe")
    if not os.path.exists(dist_exe):
        print("No se encontró dist/main.exe tras la compilación.")
        sys.exit(1)

    shutil.move(dist_exe, "rahab.exe")
    for folder in ("build", "dist"):
        if os.path.isdir(folder):
            shutil.rmtree(folder, ignore_errors=True)

    sha256 = compute_sha256("rahab.exe")
    metadata = {
        "version": version_str,
        "notes": notes,
        "sha256": sha256,
    }
    with open("version.json", "w", encoding="utf-8") as f:
        json.dump(metadata, f, indent=2, ensure_ascii=False)
        f.write("\n")

    print(f"Listo: rahab.exe v{version_str} (SHA-256: {sha256})")
    print("Actualizado version.json. Haz commit y push a main para publicar la actualización.")


if __name__ == "__main__":
    main()
