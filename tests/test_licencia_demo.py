import time
import pytest
from utils import licencia as lic

@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(lic,"_ARCHIVO_ESTADO",tmp_path/"licencia.json")
    monkeypatch.setattr(lic,"_ARCHIVO_DEVICE",tmp_path/"device_id.txt")
    monkeypatch.setattr(lic,"_ARCHIVO_DEMO_LOCK",tmp_path/".demo_lock")
    monkeypatch.setattr(lic,"obtener_device_id",lambda:"device-test")

def test_demo_30_dias_y_vencimiento(monkeypatch):
    now=1_800_000_000
    monkeypatch.setattr(lic.time,"time",lambda:now)
    assert lic.estado_demo()=="disponible"
    assert lic.activar_demo()[0]
    assert lic.dias_demo_restantes()==30
    monkeypatch.setattr(lic.time,"time",lambda:now+30*86400)
    assert lic.estado_demo()=="vencida"
    assert not lic.esta_activada_local()
    assert not lic.activar_demo()[0]

def test_verificar_no_activa_dispositivo(monkeypatch):
    class Response:
        status_code=200
        def json(self): return {"valid":True}
    monkeypatch.setattr(lic.requests,"get",lambda *a,**k:Response())
    assert lic.verificar_licencia("LIC-TEST")[0] is False
    assert not lic.esta_activada_local()

def test_activar_licencia_durante_demo(monkeypatch):
    class Response:
        status_code=200
        def json(self): return {"success":True,"data":{"message":"Activada"}}
    monkeypatch.setattr(lic.requests,"post",lambda *a,**k:Response())
    assert lic.activar_demo()[0]
    assert lic.activar_licencia("LIC-TEST")[0]
    assert lic.esta_activada_local()
    assert lic.cargar_estado()["mode"]=="licencia"
    assert lic.demo_usado()


def test_vencimiento_sin_interrumpir_operacion(monkeypatch):
    now=1_800_000_000
    monkeypatch.setattr(lic.time,"time",lambda:now)
    assert lic.activar_demo()[0]
    assert not lic.requiere_activacion()
    monkeypatch.setattr(lic.time,"time",lambda:now+30*86400)
    assert not lic.requiere_activacion(operacion_abierta=True)
    assert not lic.requiere_activacion(pantalla_licencia=True)
    assert lic.requiere_activacion()


def test_activar_desde_primer_inicio_y_despues_de_vencer(monkeypatch):
    class Response:
        status_code = 200
        def json(self): return {"success":True,"data":{}}
    monkeypatch.setattr(lic.requests,"post",lambda *a,**k:Response())
    assert lic.activar_licencia("LIC-TEST")[0]
    assert lic.esta_activada_local()
    assert not lic.demo_disponible()
    assert not lic.activar_demo()[0]
    lic.borrar_estado()
    now=1_800_000_000
    monkeypatch.setattr(lic.time,"time",lambda:now)
    assert lic.activar_demo()[0]
    monkeypatch.setattr(lic.time,"time",lambda:now+30*86400)
    assert lic.estado_demo()=="vencida"
    assert lic.activar_licencia("LIC-TEST")[0]
    assert lic.esta_activada_local()
    assert not lic.demo_disponible()

def test_error_de_activacion_conserva_demo(monkeypatch):
    class Response:
        status_code = 403
        def json(self): return {"error":"Licencia inválida"}
    assert lic.activar_demo()[0]
    before=lic.cargar_estado()
    monkeypatch.setattr(lic.requests,"post",lambda *a,**k:Response())
    assert not lic.activar_licencia("LIC-INVALIDA")[0]
    assert lic.cargar_estado()==before
    assert lic.esta_activada_local()
