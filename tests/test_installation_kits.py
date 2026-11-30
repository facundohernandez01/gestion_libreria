"""Kits públicos y asistente de distribución sin claves privadas."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zipfile import ZipFile
import hashlib
import json
import os

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from services.installation_kits import (
    crear_kit_conexion, datos_ca, listar_instaladores, validar_url_servidor,
)


@pytest.fixture
def ca_publica(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, "IntraShop local CA - test"),
    ])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(timezone.utc) - timedelta(days=1))
        .not_valid_after(datetime.now(timezone.utc) + timedelta(days=7))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(key, hashes.SHA256())
    )
    public = cert.public_bytes(serialization.Encoding.PEM)
    path = tmp_path / "intrashop-root-ca.crt"
    path.write_bytes(public)
    return path, public, cert.fingerprint(hashes.SHA256()).hex().upper()


def test_kit_de_tótem_contiene_ca_publica_pero_ningun_secreto(ca_publica, tmp_path):
    ca, public, fingerprint = ca_publica
    dst = tmp_path / "conexion-totem.zip"
    res = crear_kit_conexion(
        dst, "https://192.168.1.10", "totem", certificado=ca,
    )
    assert res["url"] == "https://192.168.1.10"
    assert res["sha256_ca"] == fingerprint
    with ZipFile(dst) as archive:
        assert set(archive.namelist()) == {
            "conexion.json", "intrashop-root-ca.crt", "INSTRUCCIONES.txt",
            "Abrir-IntraShop.url",
        }
        assert archive.read("intrashop-root-ca.crt") == public
        shortcut = archive.read("Abrir-IntraShop.url")
        assert shortcut == (
            b"[InternetShortcut]" + bytes([13, 10])
            + b"URL=https://192.168.1.10/intrashop/" + bytes([13, 10])
        )
        manifest = json.loads(archive.read("conexion.json"))
        assert manifest["servidor"] == "https://192.168.1.10"
        assert manifest["catalogo"] == "https://192.168.1.10/intrashop/"
        assert manifest["ca_sha256"] == fingerprint
        assert manifest["credenciales_incluidas"] is False
        assert "api_key" not in json.dumps(manifest).lower()
        assert "token" not in json.dumps(manifest).lower()
        assert "pairing_code" not in json.dumps(manifest).lower()


def test_kit_para_pos_cliente_sin_api_key(ca_publica, tmp_path):
    ca, _, _ = ca_publica
    destino = tmp_path / "pos-kit.zip"
    crear_kit_conexion(destino, "https://10.2.3.4", "pos", certificado=ca)
    with ZipFile(destino) as archive:
        data = json.loads(archive.read("conexion.json"))
        assert data["tipo"] == "pos"
        assert data["requiere_emparejamiento_pos_server"] is True


@pytest.mark.parametrize("url", [
    "", "http://192.168.1.10", "https://example.com",
    "https://8.8.8.8", "https://127.0.0.1",
    "https://192.168.1.2:8000", "https://192.168.1.2:abc",
    "https://user:pass@192.168.1.10", "https://192.168.1.2/secret",
    "https://192.168.1.2?key=secret",
    "https://192.168.1.2#fragment",
    "https://[::1]",
])
def test_no_generar_kits_con_destinos_inseguros(url, ca_publica, tmp_path):
    ca, _, _ = ca_publica
    with pytest.raises(ValueError):
        crear_kit_conexion(tmp_path / "bad.zip", url, "totem", certificado=ca)
    assert not (tmp_path / "bad.zip").exists()


def test_certificado_privado_nunca_es_exportado(tmp_path):
    cert = tmp_path / "root.key"
    cert.write_text(
        "-----BEGIN PRIVATE KEY-----\nSECRETO\n-----END PRIVATE KEY-----\n",
        encoding="ascii",
    )
    with pytest.raises(ValueError):
        datos_ca(cert)


def test_listado_builds_solo_artefactos_reales(tmp_path):
    empty = listar_instaladores(tmp_path / "no-existe")
    assert all(not rows for rows in empty.values())
    root = tmp_path / "builds"
    root.mkdir()
    for name in ("IntraShop-0.1.0-setup.exe", "IntraShopServer-0.1.0.msi",
                 "Kiosmico-0.1.0.exe", "descarga-falsa.exe", "IntraShop-evil.sh"):
        (root / name).write_bytes(b"build-placeholder-for-test")
    symlink = root / "IntraShop-no-verificado.exe"
    symlink.symlink_to(root / "IntraShop-0.1.0-setup.exe")
    result = listar_instaladores(root)
    assert [item["nombre"] for item in result["totem"]] == ["IntraShop-0.1.0-setup.exe"]
    assert [item["nombre"] for item in result["pos"]] == ["Kiosmico-0.1.0.exe"]
    assert [item["nombre"] for item in result["servidor"]] == ["IntraShopServer-0.1.0.msi"]


def test_gui_no_ofrece_descarga_ficticia_ni_clave_global():
    root = Path(__file__).resolve().parents[1]
    gui = (root / "pos_server_gui.py").read_text(encoding="utf-8")
    assert "def distribution_wizard(self):" in gui
    assert '("Instalar / conectar equipo", self.distribution_wizard)' in gui
    assert 'kits.listar_instaladores()' in gui
    assert "Exportar kit de conexión" in gui
    assert "self._autorizar_kit_instalacion()" in gui
    assert "actor.get(\"es_admin\")" in gui
    assert "self._admin_unlock_until" in gui
    assert "https://" in gui
    assert "api_key" not in (
        root / "services/installation_kits.py"
    ).read_text().split('manifest = {')[1].split('}')[0].lower()


def test_pos_importa_ca_sin_instalarla_en_sistema(ca_publica, tmp_path):
    import ssl
    from services import client_tls
    ca, _, fingerprint = ca_publica
    kit = tmp_path / "pos.zip"
    trust = tmp_path / "trust.json"
    url = "https://192.168.1.10"
    crear_kit_conexion(kit, url, "pos", certificado=ca)
    address, pem, digest = client_tls.leer_kit(kit)
    assert (address, digest) == (url, fingerprint)
    with pytest.raises(ValueError):
        client_tls.guardar_confianza(address, pem, "0" * 64, destino=trust)
    assert not trust.exists()
    client_tls.guardar_confianza(address, pem, digest, destino=trust)
    options = client_tls.opciones_http(url, origen=trust)
    assert options["trust_env"] is False
    assert options["verify"].verify_mode == ssl.CERT_REQUIRED
    assert options["verify"].check_hostname
    assert options["verify"].minimum_version == ssl.TLSVersion.TLSv1_2
    assert options["verify"].cert_store_stats()["x509_ca"] == 1
    for other in ("http://192.168.1.10", "https://192.168.1.11"):
        with pytest.raises(ValueError):
            client_tls.opciones_http(other, origen=trust)


def test_pos_rechaza_kit_de_totem_y_huella_adulterada(ca_publica, tmp_path):
    from services import client_tls
    ca, public, fingerprint = ca_publica
    kit = tmp_path / "totem.zip"
    crear_kit_conexion(kit, "https://192.168.1.10", "totem", certificado=ca)
    with pytest.raises(ValueError):
        client_tls.leer_kit(kit)
    forged = tmp_path / "forged.zip"
    with ZipFile(forged, "w") as archive:
        archive.writestr("conexion.json", json.dumps({
            "schema": "intrashop-client-kit/v1", "tipo": "pos",
            "servidor": "https://192.168.1.10", "ca_sha256": "0" * 64,
        }))
        archive.writestr("intrashop-root-ca.crt", public)
    with pytest.raises(ValueError):
        client_tls.leer_kit(forged)


def test_mp_bindings_usa_confianza_local(monkeypatch):
    from adapters import mp_bindings, entregas
    import ssl
    import httpx
    base = "https://192.168.1.10"
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    monkeypatch.setattr(mp_bindings, "modo_actual", lambda: "cliente")
    monkeypatch.setattr(mp_bindings, "_server_url", lambda: base)
    monkeypatch.setattr(entregas, "_session_token", "test-session")
    def tls(url):
        assert url == base
        return {"verify": context, "trust_env": False}
    monkeypatch.setattr(mp_bindings, "opciones_http", tls)
    def request(method, url, **kwargs):
        assert url == base + "/tienda/admin/mp-bindings"
        assert kwargs["verify"] is context
        assert kwargs["trust_env"] is False
        return httpx.Response(200, json=[], request=httpx.Request(method, url))
    monkeypatch.setattr(mp_bindings.httpx, "request", request)
    assert mp_bindings.listar() == []


def test_importar_suite_verifica_integridad_y_conserva_anterior(tmp_path):
    import hashlib
    import json
    from zipfile import ZipFile
    from services.installation_kits import importar_suite
    artifact = tmp_path / "suite.zip"
    output = tmp_path / "builds"
    prefixes = {"pos": "Kiosmico", "servidor": "IntraShopServer", "totem": "IntraShop"}
    rows = []
    with ZipFile(artifact, "w") as z:
        for role, prefix in prefixes.items():
            for os in ("windows", "linux"):
                name = f"{prefix}-{os}-test.zip"
                payload = name.encode()
                z.writestr("distribution/builds/" + name, payload)
                rows.append({"file":name, "role":role, "platform":os, "bytes":len(payload), "sha256":hashlib.sha256(payload).hexdigest()})
        z.writestr("distribution/builds/manifest.json", json.dumps({"schema":"intrashop-suite/v1","artifacts":rows}))
    assert importar_suite(artifact, output) == 6
    assert len(list(output.glob("*.zip"))) == 6
    rows[0]["sha256"] = "0"*64
    with ZipFile(artifact, "w") as z:
        for row in rows:
            z.writestr("distribution/builds/" + row["file"], row["file"].encode())
        z.writestr("distribution/builds/manifest.json", json.dumps({"schema":"intrashop-suite/v1","artifacts":rows}))
    with pytest.raises(ValueError, match="SHA-256"):
        importar_suite(artifact, output)
    assert len(list(output.glob("*.zip"))) == 6


def test_kit_native_https_unprivileged_port(tmp_path, ca_publica):
    from services.installation_kits import validar_url_servidor
    assert validar_url_servidor("https://192.168.1.42:8443") == "https://192.168.1.42:8443"


def test_vinculacion_fallida_no_sustituye_perfil_ni_expone_credencial(ca_publica,tmp_path,monkeypatch):
    from services import client_tls
    _, public, fingerprint = ca_publica
    profile = tmp_path/"trust.json"
    a = "https://192.168.1.10"
    b = "https://192.168.1.11"
    old = "posd_"+"a"*48
    new = "posd_"+"b"*48
    monkeypatch.setattr(client_tls,"vincular_pos",lambda *a,**k:old)
    client_tls.vincular_con_kit(a,public.decode(),fingerprint,"code","terminal",destino=profile)
    snapshot = profile.read_bytes()
    def reject(*a,**k):
        raise ValueError("Código vencido")
    monkeypatch.setattr(client_tls,"vincular_pos",reject)
    with pytest.raises(ValueError):
        client_tls.vincular_con_kit(b,public.decode(),fingerprint,"code","terminal",destino=profile)
    assert profile.read_bytes()==snapshot
    assert client_tls.credencial_vinculada(origen=profile)==old
    assert client_tls.opciones_pos(a,old,origen=profile)["verify"].check_hostname
    with pytest.raises(ValueError):
        client_tls.opciones_pos(b,old,origen=profile)
    with pytest.raises(ValueError):
        client_tls.opciones_pos("http://192.168.1.10",old,origen=profile)
    with pytest.raises(ValueError):
        client_tls.opciones_pos(a,old,origen=tmp_path/"missing.json")
    monkeypatch.setattr(client_tls,"vincular_pos",lambda *a,**k:new)
    client_tls.vincular_con_kit(b,public.decode(),fingerprint,"code","terminal",destino=profile)
    with pytest.raises(ValueError):
        client_tls.opciones_pos(b,old,origen=profile)
    assert client_tls.opciones_pos(b,new,origen=profile)["verify"].check_hostname
