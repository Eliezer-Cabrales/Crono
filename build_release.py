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

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
VERSION_PY_PATH = os.path.join(BASE_DIR, "version.py")


def update_version_py(new_version: str) -> str:
    with open(VERSION_PY_PATH, "r", encoding="utf-8") as f:
        content = f.read()
    updated = re.sub(
        r'APP_VERSION\s*=\s*"[^"]+"',
        f'APP_VERSION = "{new_version}"',
        content,
    )
    with open(VERSION_PY_PATH, "w", encoding="utf-8") as f:
        f.write(updated)
    return content


def _restore_version_py(original_content: str) -> None:
    try:
        with open(VERSION_PY_PATH, "w", encoding="utf-8") as f:
            f.write(original_content)
    except OSError:
        pass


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

    original_version_py = update_version_py(version_str)
    version_info_path = os.path.join(BASE_DIR, "version_info.txt")
    write_windows_version_info(version_str, version_info_path)
    print(f"Compilando Rahab v{version_str}...")

    try:
        result = subprocess.run(
            [sys.executable, "-m", "PyInstaller", "--clean", "--noconfirm", "main.spec"],
            cwd=BASE_DIR,
            check=False,
        )
    finally:
        if os.path.exists(version_info_path):
            try:
                os.remove(version_info_path)
            except OSError:
                pass

    if result.returncode != 0:
        _restore_version_py(original_version_py)
        print("Error al compilar con PyInstaller. Se restauró version.py.")
        sys.exit(result.returncode)

    dist_exe = os.path.join(BASE_DIR, "dist", "main.exe")
    if not os.path.exists(dist_exe):
        _restore_version_py(original_version_py)
        print("No se encontró dist/main.exe tras la compilación. Se restauró version.py.")
        sys.exit(1)

    target_exe = os.path.join(BASE_DIR, "rahab.exe")
    os.replace(dist_exe, target_exe)
    for folder in ("build", "dist"):
        fpath = os.path.join(BASE_DIR, folder)
        if os.path.isdir(fpath):
            shutil.rmtree(fpath, ignore_errors=True)

    sha256 = compute_sha256(target_exe)
    metadata = {
        "version": version_str,
        "notes": notes,
        "sha256": sha256,
    }
    with open(os.path.join(BASE_DIR, "version.json"), "w", encoding="utf-8") as f:
        json.dump(metadata, f, indent=2, ensure_ascii=False)
        f.write("\n")

    print(f"Listo: rahab.exe v{version_str} (SHA-256: {sha256})")
    print("Actualizado version.json. Haz commit y push a main para publicar la actualización.")


if __name__ == "__main__":
    main()
