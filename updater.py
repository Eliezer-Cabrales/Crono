"""Comprobación y descarga segura de actualizaciones desde GitHub."""

import hashlib
import hmac
import os
import re
import subprocess
import tempfile
import time
from urllib.parse import urlparse

import requests

from version import APP_VERSION, REPO_NAME, REPO_OWNER, REPO_URL

CHECK_TIMEOUT = 8
DOWNLOAD_TIMEOUT = 30
MIN_EXE_BYTES = 100 * 1024
MAX_EXE_BYTES = 200 * 1024 * 1024

ALLOWED_UPDATE_HOSTS = frozenset({
    "github.com",
    "raw.githubusercontent.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "api.github.com",
})

USER_AGENT = f"Rahab/{APP_VERSION} (+{REPO_URL})"


def parse_version(version_str: str) -> tuple[int, ...]:
    """Convierte una cadena semver como 'v2.1.0' en una tupla de enteros."""
    if not isinstance(version_str, str):
        return (0,)
    cleaned = version_str.strip().lstrip("vV")
    parts = re.findall(r"\d+", cleaned)
    if not parts:
        return (0,)
    return tuple(int(p) for p in parts[:4])


def is_newer_version(remote_version: str, current_version: str = APP_VERSION) -> bool:
    """Devuelve True si remote_version es estrictamente mayor que current_version."""
    remote = list(parse_version(remote_version))
    current = list(parse_version(current_version))
    max_len = max(len(remote), len(current))
    remote.extend([0] * (max_len - len(remote)))
    current.extend([0] * (max_len - len(current)))
    return tuple(remote) > tuple(current)


def is_allowed_update_url(url: str) -> bool:
    """Valida que la URL de actualización sea HTTPS y pertenezca al repo de GitHub."""
    try:
        parsed = urlparse(url)
    except Exception:
        return False

    if parsed.scheme != "https":
        return False

    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_UPDATE_HOSTS:
        return False

    expected_prefix = f"/{REPO_OWNER}/{REPO_NAME}/".lower()
    if host in ("github.com", "raw.githubusercontent.com"):
        if not parsed.path.lower().startswith(expected_prefix):
            return False

    return True


def _extract_sha256_from_text(text: str) -> str | None:
    if not isinstance(text, str):
        return None
    match = re.search(r"sha-?256[\s:`*_=-]+([0-9a-fA-F]{64})", text, re.IGNORECASE)
    return match.group(1).lower() if match else None


def _get_with_safe_redirects(
    url: str,
    headers: dict,
    timeout: int,
    stream: bool = False,
    max_redirects: int = 5,
) -> requests.Response:
    """Realiza GET validando cada salto de redirección contra ALLOWED_UPDATE_HOSTS."""
    current_url = url
    for _ in range(max_redirects):
        if not is_allowed_update_url(current_url):
            raise ValueError("URL de actualización no permitida.")
        resp = requests.get(
            current_url,
            headers=headers,
            timeout=timeout,
            stream=stream,
            allow_redirects=False,
        )
        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("Location", "")
            resp.close()
            if not location:
                raise ValueError("Redirección inválida al consultar la actualización.")
            next_url = requests.compat.urljoin(current_url, location)
            if not is_allowed_update_url(next_url):
                raise ValueError("Redirección a un dominio no autorizado.")
            current_url = next_url
            continue
        return resp
    raise ValueError("Demasiadas redirecciones al consultar la actualización.")


def _check_version_json(headers: dict) -> tuple[dict | None, bool]:
    cache_bust = int(time.time())
    url = f"https://raw.githubusercontent.com/{REPO_OWNER}/{REPO_NAME}/main/version.json?t={cache_bust}"
    try:
        with _get_with_safe_redirects(url, headers=headers, timeout=CHECK_TIMEOUT) as resp:
            if resp.status_code != 200 or not is_allowed_update_url(resp.url):
                return None, False
            data = resp.json()
        if not isinstance(data, dict):
            return None, True
        version = str(data.get("version", "")).strip()
        if not version:
            return None, True
        sha256 = data.get("sha256")
        if isinstance(sha256, str):
            sha256 = sha256.strip().lower()
            if not re.fullmatch(r"[0-9a-f]{64}", sha256):
                sha256 = None
        else:
            sha256 = None
        return {
            "version": version.lstrip("vV"),
            "notes": str(data.get("notes", "")).strip(),
            "download_url": f"https://raw.githubusercontent.com/{REPO_OWNER}/{REPO_NAME}/main/rahab.exe?t={cache_bust}",
            "sha256": sha256,
            "html_url": REPO_URL,
            "source": "main",
        }, True
    except Exception:
        return None, False


def _check_github_release(headers: dict) -> tuple[dict | None, bool]:
    url = f"https://api.github.com/repos/{REPO_OWNER}/{REPO_NAME}/releases/latest"
    try:
        with _get_with_safe_redirects(url, headers=headers, timeout=CHECK_TIMEOUT) as resp:
            if resp.status_code == 404:
                return None, True
            if resp.status_code != 200 or not is_allowed_update_url(resp.url):
                return None, False
            data = resp.json()
        if not isinstance(data, dict):
            return None, True
        tag = str(data.get("tag_name", "")).strip()
        if not tag:
            return None, True

        download_url = None
        for asset in data.get("assets", []) or []:
            name = str(asset.get("name", "")).lower()
            candidate = str(asset.get("browser_download_url", ""))
            if name.endswith(".exe") and is_allowed_update_url(candidate):
                download_url = candidate
                break

        if not download_url:
            download_url = f"https://raw.githubusercontent.com/{REPO_OWNER}/{REPO_NAME}/main/rahab.exe?t={int(time.time())}"

        notes = str(data.get("body") or data.get("name") or "").strip()
        html_url = str(data.get("html_url") or REPO_URL)
        if not is_allowed_update_url(html_url):
            html_url = REPO_URL

        return {
            "version": tag.lstrip("vV"),
            "notes": notes,
            "download_url": download_url,
            "sha256": _extract_sha256_from_text(notes),
            "html_url": html_url,
            "source": "release",
        }, True
    except Exception:
        return None, False


def check_for_updates_with_status(current_version: str = APP_VERSION) -> tuple[dict | None, bool]:
    """
    Comprueba si existe una versión más reciente en el repositorio de GitHub
    (soporta tanto GitHub Releases como version.json en la rama main).
    Devuelve (info_actualizacion_o_None, hubo_conexion_con_github).
    """
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }

    main_info, main_reached = _check_version_json(headers)
    release_info, release_reached = _check_github_release(headers)
    reached = main_reached or release_reached

    best = None
    if release_info and main_info:
        if is_newer_version(main_info["version"], release_info["version"]):
            best = main_info
        else:
            best = release_info
            if not best.get("sha256") and parse_version(main_info["version"]) == parse_version(best["version"]):
                best["sha256"] = main_info.get("sha256")
    else:
        best = release_info or main_info

    if best and is_newer_version(best["version"], current_version):
        return best, True
    return None, reached


def check_for_updates(current_version: str = APP_VERSION) -> dict | None:
    """Devuelve la información de actualización si hay una versión más reciente."""
    info, _reached = check_for_updates_with_status(current_version)
    return info


def compute_sha256(file_path: str) -> str:
    """Calcula el hash SHA-256 en hexadecimal de un archivo."""
    hasher = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def download_update(
    download_url: str,
    dest_path: str,
    expected_sha256: str | None = None,
    progress_callback=None,
) -> str:
    """
    Descarga el nuevo ejecutable verificando host HTTPS en cada redirección,
    tamaño, cabecera PE ('MZ') y hash SHA-256 obligatorio.
    """
    if not is_allowed_update_url(download_url):
        raise ValueError("URL de descarga no permitida.")

    if not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha256.strip()):
        raise ValueError(
            "La actualización no incluye un hash SHA-256 válido; descarga cancelada por seguridad."
        )
    expected_sha256_clean = expected_sha256.strip().lower()

    headers = {"User-Agent": USER_AGENT}
    hasher = hashlib.sha256()
    downloaded = 0
    first_bytes = b""

    try:
        with _get_with_safe_redirects(
            download_url, headers=headers, timeout=DOWNLOAD_TIMEOUT, stream=True
        ) as resp:
            if resp.status_code != 200:
                raise ValueError(f"Error HTTP {resp.status_code} al descargar la actualización.")
            if not is_allowed_update_url(resp.url):
                raise ValueError("Redirección a un dominio no autorizado.")

            total_size = int(resp.headers.get("Content-Length") or 0)
            if total_size > MAX_EXE_BYTES:
                raise ValueError("El archivo de actualización excede el tamaño máximo permitido.")

            with open(dest_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    if len(first_bytes) < 2:
                        first_bytes += chunk[: 2 - len(first_bytes)]
                    downloaded += len(chunk)
                    if downloaded > MAX_EXE_BYTES:
                        raise ValueError("El archivo descargado excede el tamaño máximo permitido.")
                    hasher.update(chunk)
                    f.write(chunk)
                    if progress_callback:
                        progress_callback(downloaded, total_size)

        if downloaded < MIN_EXE_BYTES or first_bytes != b"MZ":
            raise ValueError("El archivo descargado no es un ejecutable de Windows válido.")

        actual_sha256 = hasher.hexdigest().lower()
        if not hmac.compare_digest(actual_sha256, expected_sha256_clean):
            raise ValueError("La verificación de integridad (SHA-256) ha fallado.")

        return dest_path
    except Exception:
        if os.path.exists(dest_path):
            try:
                os.remove(dest_path)
            except OSError:
                pass
        raise


def launch_windows_updater(
    new_exe_path: str,
    target_exe_path: str,
    parent_pid: int,
    expected_sha256: str | None = None,
) -> None:
    """
    Lanza un script PowerShell temporal que espera a que Rahab se cierre,
    verifica nuevamente el SHA-256, reemplaza el ejecutable y vuelve a abrir la nueva versión.
    """
    ps_script = """param(
    [int]$ParentPid,
    [string]$NewExe,
    [string]$TargetExe,
    [string]$ExpectedSha256 = ""
)
try {
    $targetNorm = [System.IO.Path]::GetFullPath($TargetExe)
    $deadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $deadline) {
        $stillRunning = $false
        if (Get-Process -Id $ParentPid -ErrorAction SilentlyContinue) {
            $stillRunning = $true
        } else {
            $sameExe = Get-Process -ErrorAction SilentlyContinue | Where-Object {
                try { $_.Path -and ([System.IO.Path]::GetFullPath($_.Path) -ieq $targetNorm) } catch { $false }
            }
            if ($sameExe) { $stillRunning = $true }
        }
        if (-not $stillRunning) { break }
        Start-Sleep -Milliseconds 300
    }
    if (-not (Test-Path -LiteralPath $NewExe)) {
        exit 1
    }
    if ($ExpectedSha256) {
        $actualHash = (Get-FileHash -LiteralPath $NewExe -Algorithm SHA256).Hash
        if ($actualHash -ine $ExpectedSha256) {
            Remove-Item -LiteralPath $NewExe -Force -ErrorAction SilentlyContinue
            exit 1
        }
    }
    $backupExe = "$TargetExe.bak"
    $swapped = $false
    for ($i = 0; $i -lt 30; $i++) {
        try {
            if (Test-Path -LiteralPath $backupExe) {
                Remove-Item -LiteralPath $backupExe -Force -ErrorAction SilentlyContinue
            }
            if (Test-Path -LiteralPath $TargetExe) {
                Move-Item -LiteralPath $TargetExe -Destination $backupExe -Force -ErrorAction Stop
            }
            try {
                Move-Item -LiteralPath $NewExe -Destination $TargetExe -Force -ErrorAction Stop
                $swapped = $true
                break
            } catch {
                if ((Test-Path -LiteralPath $backupExe) -and (-not (Test-Path -LiteralPath $TargetExe))) {
                    Move-Item -LiteralPath $backupExe -Destination $TargetExe -Force -ErrorAction SilentlyContinue
                }
                throw
            }
        } catch {
            Start-Sleep -Milliseconds 500
        }
    }
    if ($swapped) {
        Remove-Item -LiteralPath $backupExe -Force -ErrorAction SilentlyContinue
    } else {
        if ((Test-Path -LiteralPath $backupExe) -and (-not (Test-Path -LiteralPath $TargetExe))) {
            Move-Item -LiteralPath $backupExe -Destination $TargetExe -Force -ErrorAction SilentlyContinue
        }
        exit 1
    }
    if (Test-Path -LiteralPath $TargetExe) {
        # Limpiar variables heredadas del bootloader de PyInstaller para que el nuevo EXE
        # extraiga su propio _MEI temporal y no intente cargar python313.dll del proceso anterior.
        $env:PYINSTALLER_RESET_ENVIRONMENT = "1"
        Remove-Item Env:_MEIPASS2 -ErrorAction SilentlyContinue
        Get-ChildItem Env:_PYI_* -ErrorAction SilentlyContinue | Remove-Item -ErrorAction SilentlyContinue
        $workDir = Split-Path -LiteralPath $TargetExe -Parent
        Start-Process -FilePath $TargetExe -WorkingDirectory $workDir
    }
} finally {
    Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue
}
"""
    with tempfile.NamedTemporaryFile(
        mode="w",
        suffix=".ps1",
        prefix="rahab_update_",
        encoding="utf-8",
        delete=False,
    ) as tmp:
        tmp.write(ps_script)
        script_path = tmp.name

    clean_env = os.environ.copy()
    clean_env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    for key in list(clean_env.keys()):
        upper = key.upper()
        if upper == "_MEIPASS2" or upper.startswith("_PYI_"):
            clean_env.pop(key, None)
    if "PATH" in clean_env:
        clean_env["PATH"] = os.pathsep.join(
            p for p in clean_env["PATH"].split(os.pathsep) if "_MEI" not in p
        )

    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        script_path,
        "-ParentPid",
        str(int(parent_pid)),
        "-NewExe",
        os.path.abspath(new_exe_path),
        "-TargetExe",
        os.path.abspath(target_exe_path),
    ]
    if expected_sha256 and re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha256.strip()):
        cmd.extend(["-ExpectedSha256", expected_sha256.strip().lower()])

    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen(
        cmd,
        env=clean_env,
        creationflags=creation_flags,
        close_fds=True,
    )
