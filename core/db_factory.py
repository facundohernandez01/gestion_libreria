"""Standalone edition: SQLite only."""
def crear_acceso_datos():
    from database_manager import DatabaseManager
    return DatabaseManager(), "local"

def es_servidor():
    return False

def modo_actual():
    return "local"
