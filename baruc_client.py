"""Cliente seguro para la API de Baruc y cifrado DPAPI del token."""

import base64
import ctypes
from ctypes import wintypes
import ipaddress
import json
import os
import re
import socket
import unicodedata
from datetime import datetime
from urllib.parse import urlparse

import requests

from version import APP_VERSION, REPO_URL

BARUC_TIMEOUT = 10
MAX_BARUC_BYTES = 2 * 1024 * 1024  # 2 MB
BARUC_ENDPOINT_PATH = "/api/v1/rahab"
BARUC_PROGRAM_ENDPOINT_PATH = "/api/v1/rahab/program"
BARUC_TIMINGS_ENDPOINT_PATH = "/api/v1/rahab/timings"
DPAPI_ENTROPY = b"Rahab-Baruc-Token-v1"
DPAPI_PROGRAM_ENTROPY = b"Rahab-Baruc-Program-Token-v1"
DPAPI_TIMINGS_ENTROPY = b"Rahab-Baruc-Timings-Token-v1"
CRYPTPROTECT_UI_FORBIDDEN = 0x01

USER_AGENT = f"Rahab/{APP_VERSION} (+{REPO_URL})"

_DOMAIN_REGEX = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$"
)


class BarucError(Exception):
    """Error controlado y seguro (nunca incluye el token) al conectar con Baruc."""


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _make_blob(raw: bytes) -> tuple[_DATA_BLOB, ctypes.Array]:
    buf = ctypes.create_string_buffer(raw, len(raw))
    blob = _DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    return blob, buf


def protect_token(plain_token: str, entropy: bytes = DPAPI_ENTROPY) -> str:
    """
    Cifra el token usando Windows DPAPI (vinculado al usuario actual de Windows
    más entropía específica de Rahab) y devuelve una cadena Base64.
    Nunca almacena el token en texto plano.
    """
    token = clean_token(plain_token)
    if not token:
        raise ValueError("El token está vacío.")

    if os.name != "nt":
        raise RuntimeError(
            "El almacenamiento cifrado DPAPI solo está disponible en Windows."
        )

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    in_blob, _in_buf = _make_blob(token.encode("utf-8"))
    ent_blob, _ent_buf = _make_blob(entropy)
    out_blob = _DATA_BLOB()

    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "Rahab Baruc API Token",
        ctypes.byref(ent_blob),
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise RuntimeError("No se pudo cifrar el token con Windows DPAPI.")

    try:
        encrypted = ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)

    return base64.b64encode(encrypted).decode("ascii")


def unprotect_token(protected_b64: str, entropy: bytes = DPAPI_ENTROPY) -> str | None:
    """
    Descifra un token previamente protegido con protect_token().
    Devuelve None si está vacío, corrupto o no pertenece a este usuario de Windows.
    """
    if not protected_b64 or not isinstance(protected_b64, str):
        return None
    if os.name != "nt":
        return None

    try:
        encrypted = base64.b64decode(protected_b64.encode("ascii"), validate=True)
    except Exception:
        return None

    if not encrypted:
        return None

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    in_blob, _in_buf = _make_blob(encrypted)
    ent_blob, _ent_buf = _make_blob(entropy)
    out_blob = _DATA_BLOB()

    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        ctypes.byref(ent_blob),
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        return None

    try:
        raw = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        token = clean_token(raw.decode("utf-8"))
        return token or None
    except Exception:
        return None
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def clean_token(raw_token: str) -> str:
    """Normaliza un token introducido por el usuario (sin espacios ni prefijo Bearer)."""
    if not isinstance(raw_token, str):
        return ""
    token = raw_token.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    # Rechazar saltos de línea o caracteres de control (header injection)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in token):
        return ""
    return token


def normalize_baruc_domain(raw_domain: str) -> str:
    """
    Limpia y valida el dominio de Baruc (por ejemplo, 'chiclanalevante.com').
    Si el usuario pegó una URL con https:// o ruta, extrae solo el dominio.
    Lanza ValueError si el dominio no es válido.
    """
    if not isinstance(raw_domain, str):
        raise ValueError("Introduce un dominio válido (por ejemplo: chiclanalevante.com).")

    value = raw_domain.strip()
    if not value:
        raise ValueError("Introduce el dominio de Baruc (por ejemplo: chiclanalevante.com).")

    if "://" in value:
        parsed = urlparse(value)
        host = parsed.hostname or ""
        if parsed.username or parsed.password:
            raise ValueError("El dominio no debe incluir credenciales.")
    else:
        if "@" in value or " " in value or "\t" in value or "\n" in value:
            raise ValueError("El dominio contiene caracteres no válidos.")
        host = value.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        if ":" in host:
            raise ValueError("Introduce solo el dominio, sin protocolo ni puerto.")

    host = host.strip().rstrip(".").lower()
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except Exception:
        raise ValueError("El formato del dominio no es válido.")

    if not _DOMAIN_REGEX.fullmatch(ascii_host):
        raise ValueError(
            "Dominio no válido. Introduce solo el dominio, por ejemplo: chiclanalevante.com"
        )

    return ascii_host


def build_baruc_url(domain: str) -> str:
    """Construye la URL HTTPS oficial del endpoint de Baruc para Rahab."""
    clean_domain = normalize_baruc_domain(domain)
    return f"https://{clean_domain}{BARUC_ENDPOINT_PATH}"


def _is_same_baruc_host(expected_domain: str, candidate_url: str) -> bool:
    try:
        parsed = urlparse(candidate_url)
    except Exception:
        return False
    if parsed.scheme != "https":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port not in (None, 443):
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    expected = expected_domain.lower().rstrip(".")
    return bool(host) and (host == expected or host == f"www.{expected}" or f"www.{host}" == expected)


def _validate_public_dns(domain: str) -> None:
    """Rechaza dominios que resuelvan a direcciones privadas, loopback o reservadas."""
    try:
        infos = socket.getaddrinfo(domain, 443, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return

    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise BarucError(
                "El dominio de Baruc resuelve a una dirección de red privada o local no permitida."
            )


def _fetch_baruc_json(
    domain: str,
    plain_token: str,
    endpoint_path: str,
    date_ref: str | None = None,
) -> dict:
    """
    Consulta GET https://<dominio><endpoint_path> con Authorization: Bearer <token>.
    Maneja redirecciones solo dentro del mismo dominio HTTPS para evitar fugas del token.
    """
    try:
        clean_domain = normalize_baruc_domain(domain)
    except ValueError as e:
        raise BarucError(str(e)) from e

    token = clean_token(plain_token)
    if not token:
        raise BarucError("No hay un token de Baruc configurado.")

    _validate_public_dns(clean_domain)

    url = f"https://{clean_domain}{endpoint_path}"
    params = {}
    if date_ref:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(date_ref)):
            raise BarucError("Formato de fecha date_ref no válido (use YYYY-MM-DD).")
        params["date_ref"] = str(date_ref)

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Cache-Control": "no-cache",
        "User-Agent": USER_AGENT,
    }

    current_url = url
    current_params = params

    try:
        for _ in range(3):
            with requests.get(
                current_url,
                params=current_params,
                headers=headers,
                timeout=BARUC_TIMEOUT,
                stream=True,
                allow_redirects=False,
            ) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("Location", "")
                    if not location:
                        raise BarucError("Redirección inválida del servidor de Baruc.")
                    next_url = requests.compat.urljoin(current_url, location)
                    if not _is_same_baruc_host(clean_domain, next_url):
                        raise BarucError(
                            "El servidor redirigió a un dominio diferente; conexión cancelada por seguridad."
                        )
                    next_host = (urlparse(next_url).hostname or "").lower().rstrip(".")
                    _validate_public_dns(next_host)
                    current_url = next_url
                    current_params = None
                    continue

                if resp.status_code in (401, 403):
                    raise BarucError("Token inválido o servicio desactivado en Baruc.")
                if resp.status_code == 404:
                    raise BarucError(
                        f"No se encontró la API ({endpoint_path}) en {clean_domain}."
                    )
                if resp.status_code != 200:
                    raise BarucError(
                        f"Error HTTP {resp.status_code} al consultar Baruc."
                    )

                chunks = []
                total = 0
                for chunk in resp.iter_content(chunk_size=16384):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_BARUC_BYTES:
                        raise BarucError("La respuesta de Baruc excede el tamaño permitido.")
                    chunks.append(chunk)

                raw_text = b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace")
                break
        else:
            raise BarucError("Demasiadas redirecciones al conectar con Baruc.")

    except BarucError:
        raise
    except requests.exceptions.SSLError as e:
        raise BarucError(
            f"Error de certificado HTTPS al conectar con {clean_domain}."
        ) from e
    except requests.exceptions.Timeout as e:
        raise BarucError(
            f"Tiempo de espera agotado al conectar con {clean_domain}."
        ) from e
    except requests.exceptions.RequestException as e:
        raise BarucError(
            f"No se pudo conectar con {clean_domain}. Comprueba el dominio y tu conexión."
        ) from e

    try:
        data = json.loads(raw_text)
    except ValueError as e:
        raise BarucError("La respuesta de Baruc no es un JSON válido.") from e

    if not isinstance(data, dict):
        raise BarucError("Formato de respuesta inesperado desde Baruc.")

    return data


def fetch_baruc_schedule(
    domain: str,
    plain_token: str,
    date_ref: str | None = None,
) -> dict:
    """Consulta GET https://<dominio>/api/v1/rahab (participantes + modalidad Presencial/Zoom)."""
    data = _fetch_baruc_json(domain, plain_token, BARUC_ENDPOINT_PATH, date_ref=date_ref)
    if not isinstance(data.get("assignments"), list):
        raise BarucError("Formato de respuesta inesperado desde la API de participantes de Baruc.")
    return data


def fetch_baruc_program(
    domain: str,
    plain_token: str,
    date_ref: str | None = None,
) -> dict:
    """Consulta GET https://<dominio>/api/v1/rahab/program (solo títulos, orden y minutos, sin nombres ni Zoom)."""
    data = _fetch_baruc_json(domain, plain_token, BARUC_PROGRAM_ENDPOINT_PATH, date_ref=date_ref)
    if not isinstance(data.get("parts"), list):
        raise BarucError("Formato de respuesta inesperado desde la API de programa de Baruc.")
    return data


def build_assignments_from_baruc_program(program_data: dict) -> list[dict]:
    """Construye la lista de asignaciones (título + minutos) a partir de /api/v1/rahab/program."""
    if not isinstance(program_data, dict):
        return []
    raw_parts = [p for p in (program_data.get("parts") or []) if isinstance(p, dict)]
    if not raw_parts:
        return []
    raw_parts.sort(key=lambda it: it.get("order") if isinstance(it.get("order"), int) else 999)

    items = []
    for part in raw_parts:
        raw_title = str(part.get("title") or "Asignación").strip()
        order = part.get("order")
        if isinstance(order, int) and not isinstance(order, bool) and _extract_leading_order(raw_title) is None:
            title = f"{order}. {raw_title}"
        else:
            title = raw_title
        try:
            duration = max(1, min(600, int(float(part.get("duration_minutes", 5)))))
        except (ValueError, TypeError, OverflowError):
            duration = 5
        items.append({
            "title": title,
            "duration_mins": duration,
            "baruc_start_time": str(part.get("start_time") or "").strip(),
        })
    return items


def _normalize_text(text: str) -> str:
    """Normaliza texto en español (minúsculas, sin tildes ni signos) para comparar títulos."""
    if not isinstance(text, str):
        return ""
    text = re.sub(r"^\s*\d+\.\s*", "", text)
    nfkd = unicodedata.normalize("NFKD", text)
    without_accents = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-z0-9\s]+", " ", without_accents.lower())
    return " ".join(cleaned.split())


def _extract_leading_order(title: str) -> int | None:
    if not isinstance(title, str):
        return None
    match = re.match(r"^\s*(\d+)\.\s+", title)
    return int(match.group(1)) if match else None


def _extract_room_info(baruc_item: dict) -> dict:
    """Extrae participante(s), modalidad (zoom/presencial) y sala auxiliar de una asignación."""
    main_room = baruc_item.get("main_room")
    if not isinstance(main_room, dict):
        main_room = {}

    full_label = str(main_room.get("full_label") or "").strip()
    if not full_label:
        student = str(main_room.get("student") or "").strip()
        assistant = str(main_room.get("assistant") or "").strip()
        if student and assistant:
            full_label = f"{student} / {assistant}"
        else:
            full_label = student or assistant

    raw_modality = str(main_room.get("modality") or "").strip().lower()
    is_zoom_flag = main_room.get("is_zoom")

    if isinstance(is_zoom_flag, bool):
        is_zoom = is_zoom_flag or raw_modality == "zoom"
        if is_zoom:
            modality = "zoom"
        elif full_label:
            modality = raw_modality or "presencial"
        else:
            modality = ""
    elif raw_modality in ("zoom", "presencial"):
        is_zoom = raw_modality == "zoom"
        modality = raw_modality if (is_zoom or full_label) else ""
    else:
        is_zoom = False
        modality = ""

    aux_room = baruc_item.get("aux_room")
    aux_label = ""
    if isinstance(aux_room, dict):
        aux_label = str(aux_room.get("full_label") or "").strip()
        if not aux_label:
            s = str(aux_room.get("student") or "").strip()
            a = str(aux_room.get("assistant") or "").strip()
            aux_label = f"{s} / {a}" if (s and a) else (s or a)

    return {
        "assignee": full_label,
        "modality": modality,
        "is_zoom": is_zoom,
        "aux_assignee": aux_label,
        "baruc_start_time": str(baruc_item.get("start_time") or "").strip(),
    }


def _title_similarity(title_a: str, title_b: str) -> float:
    """Calcula una similitud [0.0, 1.0] entre dos títulos de asignaciones en español."""
    norm_a = _normalize_text(title_a)
    norm_b = _normalize_text(title_b)
    if not norm_a or not norm_b:
        return 0.0
    if norm_a == norm_b:
        return 1.0
    if norm_b in norm_a or norm_a in norm_b:
        return 0.85

    words_a = {w for w in norm_a.split() if len(w) > 2}
    words_b = {w for w in norm_b.split() if len(w) > 2}
    if not words_a or not words_b:
        return 0.0

    # Coincidencia por raíz de palabra (ej. 'empiece'/'empecemos', 'haga'/'hagamos')
    matched = 0
    for wa in words_a:
        if wa in words_b or any(
            len(wa) >= 4 and len(wb) >= 4 and (wa[:4] == wb[:4])
            for wb in words_b
        ):
            matched += 1

    union_size = len(words_a | words_b)
    return matched / max(1, union_size)


def enrich_assignments_with_baruc(assignments: list[dict], baruc_data: dict) -> list[dict]:
    """
    Añade campos 'assignee', 'modality', 'is_zoom', 'aux_assignee' y 'baruc_start_time'
    a la lista de asignaciones de Rahab usando los datos de Baruc.

    Estrategia de emparejamiento en dos fases:
    1. Si los números de orden coinciden 1-a-1 (misma cantidad de partes numeradas),
       asocia directamente por 'order' (evitando problemas cuando jw.org usa títulos
       específicos como '1. Ayudemos a otros...' y Baruc 'Discurso de Tesoros...').
    2. Si el número de partes difiere (ej. visita de circuito o lista parcial), prioriza
       primero coincidencias exactas/fuertes por título (como 'Estudio bíblico de la
       congregación') para evitar desplazamientos, y luego completa por 'order' y título.
    """
    if not isinstance(baruc_data, dict):
        return assignments

    baruc_items = [
        item for item in (baruc_data.get("assignments") or []) if isinstance(item, dict)
    ]

    baruc_by_order: dict[int, list[tuple[int, dict]]] = {}
    for idx, item in enumerate(baruc_items):
        order = item.get("order")
        if isinstance(order, int) and not isinstance(order, bool):
            baruc_by_order.setdefault(order, []).append((idx, item))

    def _pick_by_order(order_num: int, row_title: str) -> tuple[int, dict] | None:
        cands = [
            (b_idx, b_item)
            for b_idx, b_item in baruc_by_order.get(order_num, [])
            if b_idx not in used_baruc_indices
        ]
        if not cands:
            return None
        if len(cands) == 1:
            return cands[0]
        return max(cands, key=lambda pair: _title_similarity(row_title, str(pair[1].get("title") or "")))

    header = baruc_data.get("header") if isinstance(baruc_data.get("header"), dict) else {}
    president = str(header.get("president") or "").strip()

    # Preparar lista de índices de asignaciones regulares (excluyendo intro/conclusión)
    regular_indices: list[int] = []
    regular_orders: list[int] = []
    for row_idx, task in enumerate(assignments):
        norm_title = _normalize_text(str(task.get("title") or ""))
        if norm_title in ("palabras de introduccion", "palabras de conclusion"):
            continue
        regular_indices.append(row_idx)
        part_num = _extract_leading_order(str(task.get("title") or ""))
        if part_num is not None:
            regular_orders.append(part_num)

    row_to_baruc: dict[int, dict] = {}
    used_baruc_indices: set[int] = set()

    # Comprobar si existe correspondencia estructural exacta por 'order' (sin órdenes duplicados)
    baruc_orders_set = set(baruc_by_order.keys())
    has_unique_orders = all(len(v) == 1 for v in baruc_by_order.values())
    exact_order_structure = (
        has_unique_orders
        and bool(regular_orders)
        and len(regular_orders) == len(baruc_items)
        and set(regular_orders) == baruc_orders_set
    )

    if exact_order_structure:
        for row_idx in regular_indices:
            r_title = str(assignments[row_idx].get("title") or "")
            part_num = _extract_leading_order(r_title)
            if part_num is not None:
                picked = _pick_by_order(part_num, r_title)
                if picked is not None:
                    b_idx, b_item = picked
                    row_to_baruc[row_idx] = b_item
                    used_baruc_indices.add(b_idx)
    else:
        # Fase 1: reservar coincidencias de título muy claras (>= 0.80) para evitar desajustes
        # cuando falta o sobra alguna asignación (ej. Estudio bíblico en distinto orden).
        strong_pairs: list[tuple[float, int, int]] = []
        for row_idx in regular_indices:
            r_title = str(assignments[row_idx].get("title") or "")
            r_order = _extract_leading_order(r_title)
            for b_idx, b_item in enumerate(baruc_items):
                b_title = str(b_item.get("title") or "")
                sim = _title_similarity(r_title, b_title)
                if sim >= 0.80:
                    # Pequeño bonus si además coincide el orden
                    bonus = 0.05 if (r_order is not None and b_item.get("order") == r_order) else 0.0
                    strong_pairs.append((sim + bonus, row_idx, b_idx))

        strong_pairs.sort(key=lambda t: t[0], reverse=True)
        for _score, row_idx, b_idx in strong_pairs:
            if row_idx not in row_to_baruc and b_idx not in used_baruc_indices:
                row_to_baruc[row_idx] = baruc_items[b_idx]
                used_baruc_indices.add(b_idx)

        # Fase 2: emparejar las restantes por 'order' exacto
        for row_idx in regular_indices:
            if row_idx in row_to_baruc:
                continue
            r_title = str(assignments[row_idx].get("title") or "")
            part_num = _extract_leading_order(r_title)
            if part_num is not None:
                picked = _pick_by_order(part_num, r_title)
                if picked is not None:
                    b_idx, b_item = picked
                    row_to_baruc[row_idx] = b_item
                    used_baruc_indices.add(b_idx)

        # Fase 3: emparejamiento difuso restante por similitud de título (>= 0.45)
        for row_idx in regular_indices:
            if row_idx in row_to_baruc:
                continue
            r_title = str(assignments[row_idx].get("title") or "")
            best_b_idx = None
            best_score = 0.0
            for b_idx, b_item in enumerate(baruc_items):
                if b_idx in used_baruc_indices:
                    continue
                sim = _title_similarity(r_title, str(b_item.get("title") or ""))
                if sim > best_score:
                    best_score = sim
                    best_b_idx = b_idx
            if best_b_idx is not None and best_score >= 0.45:
                row_to_baruc[row_idx] = baruc_items[best_b_idx]
                used_baruc_indices.add(best_b_idx)

    enriched = []
    for row_idx, task in enumerate(assignments):
        updated = dict(task)
        title = str(updated.get("title") or "")
        norm_title = _normalize_text(title)

        if norm_title in ("palabras de introduccion", "palabras de conclusion"):
            if president:
                updated["assignee"] = president
                updated["modality"] = "presencial"
                updated["is_zoom"] = False
            else:
                updated.setdefault("assignee", "")
                updated.setdefault("modality", "")
                updated.setdefault("is_zoom", False)
            updated.setdefault("aux_assignee", "")
            updated.setdefault("baruc_start_time", "")
            enriched.append(updated)
            continue

        matched = row_to_baruc.get(row_idx)
        if matched:
            updated.update(_extract_room_info(matched))
        else:
            updated["assignee"] = ""
            updated["modality"] = ""
            updated["is_zoom"] = False
            updated["aux_assignee"] = ""
            updated["baruc_start_time"] = ""

        enriched.append(updated)

    return enriched


def build_assignments_from_baruc(baruc_data: dict) -> list[dict]:
    """
    Construye la lista completa de asignaciones directamente desde Baruc
    (útil como respaldo si jw.org no responde o no tiene el programa disponible).
    """
    if not isinstance(baruc_data, dict):
        return []

    raw_items = [
        item for item in (baruc_data.get("assignments") or []) if isinstance(item, dict)
    ]
    if not raw_items:
        return []

    raw_items.sort(key=lambda it: it.get("order") if isinstance(it.get("order"), int) else 999)

    items = []
    for item in raw_items:
        raw_title = str(item.get("title") or "Asignación").strip()
        order = item.get("order")
        if isinstance(order, int) and not isinstance(order, bool) and _extract_leading_order(raw_title) is None:
            title = f"{order}. {raw_title}"
        else:
            title = raw_title

        try:
            duration = max(1, min(600, int(float(item.get("duration_minutes", 5)))))
        except (ValueError, TypeError, OverflowError):
            duration = 5

        entry = {
            "title": title,
            "duration_mins": duration,
        }
        entry.update(_extract_room_info(item))
        items.append(entry)

    return items


def build_timing_report_payload(
    assignments: list[dict],
    is_weekend: bool,
    is_auto_sent: bool = False,
    app_version: str = APP_VERSION,
    meeting_date: str | None = None,
) -> dict:
    """Construye el payload JSON validado para POST /api/v1/rahab/timings en Baruc."""
    clean_items = []
    for item in (assignments or [])[:30]:
        if not isinstance(item, dict):
            continue
        title = " ".join(str(item.get("title") or "Asignación").split())[:180]
        if not title:
            title = "Asignación"
        assignee = " ".join(str(item.get("assignee") or "").split())[:140]
        raw_mod = str(item.get("modality") or "").strip().lower()
        if raw_mod not in ("presencial", "zoom"):
            raw_mod = "zoom" if item.get("is_zoom") else ""
        try:
            planned_secs = max(1, min(14400, int(round(float(item.get("duration_mins", 1)) * 60))))
        except (ValueError, TypeError, OverflowError):
            planned_secs = 60
        try:
            actual_secs = max(0, min(28800, int(round(float(item.get("actual_seconds", 0.0))))))
        except (ValueError, TypeError, OverflowError):
            actual_secs = 0
        clean_items.append(
            {
                "title": title,
                "assignee": assignee,
                "modality": raw_mod,
                "planned_seconds": planned_secs,
                "actual_seconds": actual_secs,
            }
        )

    if not clean_items:
        raise BarucError("No hay asignaciones en la tabla para enviar.")

    m_date = meeting_date if (meeting_date and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(meeting_date))) else datetime.now().strftime("%Y-%m-%d")
    m_type = "fin_semana" if is_weekend else "entre_semana"
    return {
        "meeting_date": m_date,
        "meeting_type": m_type,
        "meeting_label": "Fin de semana" if is_weekend else "Vida y Ministerio",
        "source_app": "Rahab",
        "source_version": str(app_version or APP_VERSION)[:32],
        "is_auto_sent": bool(is_auto_sent),
        "items": clean_items,
    }


def send_baruc_timing_report(
    domain: str,
    plain_token: str,
    payload: dict,
) -> dict:
    """
    Envía el informe de tiempos mediante POST https://<dominio>/api/v1/rahab/timings
    usando el token dedicado de informes. Solo permite HTTPS hacia la instancia configurada,
    rechaza IPs privadas/locales y nunca sigue redirecciones a otro dominio.
    """
    try:
        clean_domain = normalize_baruc_domain(domain)
    except ValueError as e:
        raise BarucError(str(e)) from e

    token = clean_token(plain_token)
    if not token:
        raise BarucError("No hay un token de informes de Baruc configurado.")

    if not isinstance(payload, dict) or not payload.get("items"):
        raise BarucError("El informe de tiempos está vacío.")

    _validate_public_dns(clean_domain)

    url = f"https://{clean_domain}{BARUC_TIMINGS_ENDPOINT_PATH}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Cache-Control": "no-cache",
        "User-Agent": USER_AGENT,
    }

    current_url = url
    try:
        for _ in range(3):
            with requests.post(
                current_url,
                json=payload,
                headers=headers,
                timeout=BARUC_TIMEOUT,
                stream=True,
                allow_redirects=False,
            ) as resp:
                if resp.status_code in (301, 302, 303):
                    location = resp.headers.get("Location", "")
                    next_url = requests.compat.urljoin(current_url, location) if location else ""
                    next_host = (urlparse(next_url).hostname or "").lower() if next_url else ""
                    if next_host and next_host != clean_domain and _is_same_baruc_host(clean_domain, next_url):
                        raise BarucError(
                            f"El dominio redirige (HTTP {resp.status_code}) a {next_host}. "
                            f"Configura '{next_host}' en Ajustes para enviar informes."
                        )
                    raise BarucError(
                        f"El servidor respondió con redirección HTTP {resp.status_code} en POST. "
                        f"Comprueba el dominio configurado en Ajustes."
                    )

                if resp.status_code in (307, 308):
                    location = resp.headers.get("Location", "")
                    if not location:
                        raise BarucError("Redirección inválida del servidor de Baruc.")
                    next_url = requests.compat.urljoin(current_url, location)
                    if not _is_same_baruc_host(clean_domain, next_url):
                        raise BarucError(
                            "El servidor redirigió a un dominio diferente; envío cancelado por seguridad."
                        )
                    next_host = (urlparse(next_url).hostname or "").lower().rstrip(".")
                    _validate_public_dns(next_host)
                    current_url = next_url
                    continue

                if resp.status_code in (401, 403):
                    raise BarucError(
                        "Token de informes inválido o la integración de Tiempos está desactivada en Baruc."
                    )
                if resp.status_code == 404:
                    raise BarucError(
                        f"No se encontró la API de informes de tiempos ({BARUC_TIMINGS_ENDPOINT_PATH}) en {clean_domain}."
                    )
                if resp.status_code == 429:
                    raise BarucError(
                        "Demasiados intentos hacia Baruc. Espera unos minutos antes de reintentar."
                    )

                chunks = []
                total = 0
                for chunk in resp.iter_content(chunk_size=16384):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_BARUC_BYTES:
                        raise BarucError("La respuesta de Baruc excede el tamaño permitido.")
                    chunks.append(chunk)
                raw_text = b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace")

                if resp.status_code not in (200, 201):
                    detail = ""
                    try:
                        err_json = json.loads(raw_text)
                        if isinstance(err_json, dict) and err_json.get("detail") is not None:
                            raw_detail = err_json["detail"]
                            if isinstance(raw_detail, list):
                                parts = []
                                for entry in raw_detail[:3]:
                                    if isinstance(entry, dict) and entry.get("msg"):
                                        parts.append(str(entry["msg"]))
                                    else:
                                        parts.append(str(entry))
                                detail_str = "; ".join(parts)
                            else:
                                detail_str = str(raw_detail)
                            detail_str = " ".join(detail_str.split())[:250]
                            if detail_str:
                                detail = f": {detail_str}"
                    except Exception:
                        pass
                    raise BarucError(f"Error HTTP {resp.status_code} al enviar el informe a Baruc{detail}")
                break
        else:
            raise BarucError("Demasiadas redirecciones al enviar el informe a Baruc.")
    except BarucError:
        raise
    except requests.exceptions.SSLError as e:
        raise BarucError(
            f"Error de certificado HTTPS al conectar con {clean_domain}."
        ) from e
    except requests.exceptions.Timeout as e:
        raise BarucError(
            f"Tiempo de espera agotado al enviar el informe a {clean_domain}."
        ) from e
    except requests.exceptions.RequestException as e:
        raise BarucError(
            f"No se pudo conectar con {clean_domain}. Comprueba tu conexión."
        ) from e

    try:
        data = json.loads(raw_text)
    except ValueError as e:
        raise BarucError("La respuesta de Baruc al enviar el informe no es un JSON válido.") from e

    if not isinstance(data, dict) or not data.get("ok"):
        raise BarucError("Baruc no confirmó el guardado del informe.")
    return data
