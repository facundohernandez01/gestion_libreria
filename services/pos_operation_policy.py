"""Server-side authorization for writes from individually enrolled POS devices.

Legacy shared-key mode remains a migration path. Strict mode disables it
in the existing authentication layer. Public storefront routes are separate.
"""
import re

_RULES = (
    ("POST", r"/config", ("CONFIGURACION",)),
    ("POST", r"/productos", ("ARTICULOS",)),
    ("POST", r"/productos/\d+/eliminar", ("ARTICULOS",)),
    ("POST", r"/productos/\d+/stock", ("STOCK",)),
    ("PUT", r"/tienda/admin/productos/\d+", ("ARTICULOS",)),
    ("POST", r"/cajas/abrir", ("CAJA",)),
    ("POST", r"/cajas/\d+/(?:cerrar|gastos)", ("CAJA",)),
    ("POST", r"/ventas(?:/factura)?", ("VENTAS",)),
    ("POST", r"/proveedores(?:/obtener-o-crear|/\d+/eliminar)?", ("PROVEEDORES", "COMPRAS")),
    ("POST", r"/reposicion/productos/\d+/ingresar", ("STOCK",)),
    ("POST", r"/reposicion/ordenes(?:/\d+/(?:actualizar|confirmar|cancelar))?", ("COMPRAS",)),
    ("POST", r"/reposicion/ordenes/\d+/recibir", ("COMPRAS", "STOCK")),
)

def permisos_operacion(method, path):
    return next((permissions for verb, pattern, permissions in _RULES
                 if verb == method and re.fullmatch(pattern, path.rstrip("/"))), ())
