from pathlib import Path

def test_local_ignora_modo_y_db_de_intrashop(monkeypatch,tmp_path):
    monkeypatch.setenv("MODO_RED","cliente")
    monkeypatch.setenv("DB_PATH",str(tmp_path/"intrashop.db"))
    monkeypatch.setenv("XDG_DATA_HOME",str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA",str(tmp_path))
    from utils.paths import db_path
    from core import db_factory
    from database_manager import DatabaseManager
    from core.settings import settings
    monkeypatch.setattr(settings,"db_path",db_path())
    db,mode=db_factory.crear_acceso_datos()
    assert mode=="local" and isinstance(db,DatabaseManager)
    assert Path(db.db_path)==tmp_path/"KiosmicoStandalone"/"libreria.db"
    assert not (tmp_path/"intrashop.db").exists()
    assert db.es_primer_uso()
    assert db.autenticar_usuario("admin","admin") is None
    admin=next(u for u in db.listar_usuarios() if u["es_admin"])
    uid,error=db.guardar_usuario({"id":admin["id"],"usuario":"admin","clave":"MiClaveSegura123","rol_id":admin["rol_id"],"activo":True})
    assert uid,error
    assert db.autenticar_usuario("admin","MiClaveSegura123")
    db.marcar_primer_uso(False)
    assert not db.es_primer_uso()
