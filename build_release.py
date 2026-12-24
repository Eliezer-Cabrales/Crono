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


def main() -> None:
    version_str = sys.argv[1].lstrip("vV") if len(sys.argv) >= 2 else APP_VERSION
    notes = sys.argv[2] if len(sys.argv) >= 3 else f"Versión {version_str}"

    if not re.fullmatch(r"\d+(\.\d+){1,3}", version_str):
        print(f"Versión inválida: {version_str}. Usa formato semver como 2.2.0.")
        sys.exit(1)

    update_version_py(version_str)
    print(f"Compilando Rahab v{version_str}...")

    result = subprocess.run(
        [sys.executable, "-m", "PyInstaller", "--clean", "--noconfirm", "main.spec"],
        check=False,
    )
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
