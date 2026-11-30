"""Confianza TLS privada del cliente, sin modificar certificados del sistema."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import ssl
import tempfile
from pathlib import Path
from zipfile import ZipFile

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from services.installation_kits import validar_url_servidor

TRUST_FILE = Path.home() / ".config" / "intrashop" / "pos_trust.json"


def leer_kit(path: Path) -> tuple[str, str, str]:
    """Leer solo dos entradas acotadas; nunca extraer archivos del ZIP."""
    with ZipFile(path) as archive:
        for name, limit in (("conexion.json", 16384), ("intrashop-root-ca.crt", 32768)):
            entries = [i for i in archive.infolist() if i.filename == name]
            if len(entries) != 1 or entries[0].file_size > limit:
                raise ValueError("Kit de conexión inválido")
        manifest = json.loads(archive.read("conexion.json"))
        pem = archive.read("intrashop-root-ca.crt").decode("ascii")
    if manifest.get("schema") != "intrashop-client-kit/v1" or manifest.get("tipo") != "pos":
        raise ValueError("Seleccioná un kit de conexión para POS")
    url = validar_url_servidor(manifest["servidor"])
    fingerprint = _fingerprint(pem)
    if not hmac.compare_digest(fingerprint, str(manifest.get("ca_sha256", "")).upper()):
        raise ValueError("El certificado no coincide con el kit")
    return url, pem, fingerprint


def _fingerprint(pem: str) -> str:
    if pem.count("-----BEGIN CERTIFICATE-----") != 1 or "PRIVATE KEY" in pem:
        raise ValueError("Se requiere un único certificado público")
    cert = x509.load_pem_x509_certificate(pem.encode("ascii"))
    if not cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
        raise ValueError("El certificado no corresponde a una CA")
    return cert.fingerprint(hashes.SHA256()).hex().upper()


def _perfil_confirmado(url, pem, huella_confirmada):
    url = validar_url_servidor(url)
    fingerprint = _fingerprint(pem)
    if not hmac.compare_digest(fingerprint, huella_confirmada.replace(" ", "").replace(":", "").upper()):
        raise ValueError("La huella no coincide con POS Server")
    return {"url": url, "ca": pem, "sha256": fingerprint}


def guardar_confianza(url: str, pem: str, huella_confirmada: str, *, destino=None):
    """Guardar solo confianza pública; la vinculación usa otro flujo."""
    data = _perfil_confirmado(url, pem, huella_confirmada)
    _guardar_perfil(data, destino=destino)


def _guardar_perfil(data, *, destino=None):
    path = Path(destino or TRUST_FILE)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def opciones_http(url: str, *, origen=None) -> dict:
    """No usar proxies ambientales ni degradar una conexión vinculada a HTTP."""
    path = Path(origen or TRUST_FILE)
    if not path.exists():
        return {"trust_env": False}
    data = json.loads(path.read_text(encoding="utf-8"))
    return _opciones_perfil(url, data)


def _opciones_perfil(url, data):
    if url.rstrip("/") != data["url"]:
        raise ValueError("La dirección no coincide con el comercio autorizado. Importá su kit de conexión.")
    if not hmac.compare_digest(_fingerprint(data["ca"]), data["sha256"]):
        raise ValueError("El certificado local de confianza está dañado")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_verify_locations(cadata=data["ca"])
    return {"verify": context, "trust_env": False}


def credencial_vinculada(*, origen=None):
    path = Path(origen or TRUST_FILE)
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    token = data.get("credential")
    if token is None:
        return None
    if not isinstance(token, str) or not token.startswith("posd_") or len(token) != 53:
        raise ValueError("Credencial local inválida. Volvé a vincular la caja.")
    return token


def opciones_pos(url, token, *, origen=None):
    if not isinstance(token, str) or not token.startswith("posd_"):
        return opciones_http(url, origen=origen)
    path = Path(origen or TRUST_FILE)
    if not path.is_file():
        raise ValueError("Importá el kit y volvé a vincular la caja antes de conectar.")
    data = json.loads(path.read_text(encoding="utf-8"))
    current = data.get("credential")
    if not isinstance(current, str) or not hmac.compare_digest(token, current):
        raise ValueError("La credencial no pertenece al perfil actual. Volvé a vincular la caja.")
    return _opciones_perfil(url, data)


def vincular_con_kit(url, pem, huella_confirmada, codigo, terminal_id, *, destino=None):
    """Commit atomically only after the authenticated pairing succeeded."""
    data = _perfil_confirmado(url, pem, huella_confirmada)
    options = _opciones_perfil(data["url"], data)
    token = vincular_pos(data["url"], codigo, terminal_id, options=options)
    data["credential"] = token
    _guardar_perfil(data, destino=destino)
    return token


def vincular_con_perfil(url, codigo, terminal_id):
    path = TRUST_FILE
    if not path.is_file():
        raise ValueError("Importá primero el kit del comercio.")
    data = json.loads(path.read_text(encoding="utf-8"))
    token = vincular_pos(url, codigo, terminal_id, options=_opciones_perfil(url, data))
    data["credential"] = token
    _guardar_perfil(data)
    return token


def vincular_pos(url: str, codigo: str, terminal_id: str, *, options=None) -> str:
    """Canjear un código exclusivamente con la CA del comercio ya confirmada."""
    import httpx

    url = validar_url_servidor(url)
    options = opciones_http(url) if options is None else options
    if not isinstance(options.get("verify"), ssl.SSLContext):
        raise ValueError("Importá y confirmá primero el kit de conexión del comercio.")
    code = (codigo or "").strip()
    if not code or len(code) > 32:
        raise ValueError("Ingresá un código de vinculación válido.")
    try:
        response = httpx.post(
            url + "/pos/devices/pair",
            json={"codigo": code, "terminal_id": terminal_id},
            timeout=10, follow_redirects=False, **options,
        )
    except httpx.RequestError as exc:
        raise ConnectionError("No se pudo establecer una conexión segura con POS Server.") from exc
    if response.status_code != 200:
        raise ValueError("No se pudo vincular la caja. Verificá el código y su vencimiento.")
    try:
        token = response.json()["credential"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError("Respuesta de vinculación inválida.") from exc
    if not isinstance(token, str) or not token.startswith("posd_") or len(token) != 53:
        raise ValueError("Credencial de terminal inválida.")
    return token
