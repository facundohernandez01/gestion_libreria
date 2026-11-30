"""App principal Flet — navegación caja → principal → modales."""
import asyncio
import logging
import os
import sys
import time
from pathlib import Path

# Trabajar siempre junto al ejecutable/script: imprescindible en modo servicio
# de Windows (SCM arranca con cwd = System32).
def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _es_modo_web() -> bool:
    return os.getenv("FLET_FORCE_WEB_SERVER", "").strip().lower() in (
        "1", "true", "yes", "on"
    )


def _duracion_splash() -> float:
    try:
        return max(0.0, float(os.getenv("SPLASH_SEGUNDOS", "2.0")))
    except ValueError:
        return 2.0


def _preparar_icono_ventana() -> None:
    if _es_modo_web():
        return
    try:
        from utils.app_icon import aplicar_icono_ventana

        aplicar_icono_ventana(_base_dir() / "img" / "kiosmico_logo.png")
    except Exception:
        pass


def _lanzar_splash() -> str | None:
    """Abre la ventana de presentación en un proceso aparte.

    Devuelve la ruta del archivo que debe crearse para cerrarla, o None si no
    se pudo lanzar (por ejemplo, en modo web o sin Tkinter).
    """
    global _SPLASH_START
    if _es_modo_web():
        return None
    ruta = _base_dir() / "img" / "kiosmico_splash.png"
    if not ruta.is_file():
        return None
    try:
        import importlib.util
        import subprocess
        import tempfile

        if (importlib.util.find_spec("tkinter") is None
                or importlib.util.find_spec("_tkinter") is None
                or importlib.util.find_spec("PIL.ImageTk") is None):
            return None

        cierre = Path(tempfile.gettempdir()) / f"kiosmico_splash_{os.getpid()}.done"
        try:
            cierre.unlink()
        except OSError:
            pass

        env = dict(os.environ)
        env["SPLASH_IMAGE"] = str(ruta)
        env["SPLASH_CLOSE_FILE"] = str(cierre)
        env.setdefault("SPLASH_MIN_MS", "700")
        env.setdefault("SPLASH_MAX_MS", "30000")

        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--splash"]
        else:
            cmd = [sys.executable, str(_base_dir() / "utils" / "splash_window.py")]

        opciones = {
            "cwd": str(_base_dir()),
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "nt":
            opciones["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            opciones["start_new_session"] = True
        subprocess.Popen(cmd, **opciones)
        _SPLASH_START = time.monotonic()
        return str(cierre)
    except Exception:
        return None


def _cerrar_splash(ruta: str | None) -> None:
    if not ruta:
        return
    try:
        Path(ruta).write_text("1", encoding="utf-8")
    except OSError:
        pass


_SPLASH_CLOSE_FILE: str | None = None
_SPLASH_START: float | None = None


os.chdir(_base_dir())

if __name__ == "__main__" and "--splash" in sys.argv:
    from utils.splash_window import mostrar_splash

    mostrar_splash()
    raise SystemExit(0)

import flet as ft
from ui.paleta import N

from core.settings import settings
from core.db_factory import crear_acceso_datos
from ui.helpers import abrir_dialogo

logging.basicConfig(level=getattr(logging, settings.log_level.upper(), logging.INFO))


class LibreriaApp:
    def __init__(self, page: ft.Page, modo_web: str = "admin",
                 codigo_inicial: str | None = None):
        self.page = page
        self.codigo_inicial = codigo_inicial
        self._token_sesion = None
        self._restauracion_intentada = False
        self._prefs = None
        self.modo_web = "admin"
        self.es_web = False
        self._splash_close_file: str | None = None
        self.page.title = f"Sistema de Gestión — {settings.nombre_negocio}"
        from ui.theme import aplicar_tema

        aplicar_tema(self.page)

        # Acceso a datos: local (SQLite) o cliente (HTTP FastAPI)
        self.db, self.modo = crear_acceso_datos()
        self.caja_actual = None

        self.vista_actual = None
        self._pantalla_licencia = False
        self.autenticado = False
        self.usuario = {}
        self.permisos = {}
        self.es_admin = False

        # Atajos de teclado centralizados (ShortcutManager, como el build)
        from utils.shortcuts import ShortcutManager

        self.sm = ShortcutManager(page)
        self.sm.register("q", lambda: self.mostrar_nueva_venta("descripcion"))
        self.sm.register("w", lambda: self.mostrar_nueva_venta("codigo"))

        # Escape cierra el modal abierto (login, ajustes, venta, etc.)
        page.on_keyboard_event = self._on_keyboard
        self.page.run_task(self._vigilar_licencia)

        if self.es_web:
            try:
                self.page.run_task(self._mostrar_splash)
            except Exception:
                self.iniciar()
            return

        # Escritorio: ventana de presentación independiente y luego ventana
        # principal maximizada. Si no se pudo abrir el splash, se muestra la
        # ventana directamente.
        self._splash_close_file = _SPLASH_CLOSE_FILE
        if self._splash_close_file:
            try:
                self.page.run_task(self._mostrar_splash_externo)
                return
            except Exception:
                _cerrar_splash(self._splash_close_file)
                self._splash_close_file = None
        self._mostrar_ventana()
        self.iniciar()

    def _mostrar_ventana(self):
        try:
            self.page.window.visible = True
            self.page.window.maximized = True
            self.page.update()
        except Exception:
            pass

    async def _mostrar_splash_externo(self):
        try:
            inicio = _SPLASH_START or time.monotonic()
            restante = _duracion_splash() - (time.monotonic() - inicio)
            await asyncio.sleep(max(0.0, restante))
        finally:
            try:
                self.iniciar()
            finally:
                self._mostrar_ventana()
                _cerrar_splash(self._splash_close_file)

    async def _mostrar_splash(self):
        ruta = _base_dir() / "img" / "kiosmico_splash.png"
        try:
            if not ruta.is_file():
                return
            self._set_vista(ft.Container(
                content=ft.Image(src=ruta.read_bytes(), fit=ft.BoxFit.CONTAIN,
                                 expand=True),
                alignment=ft.Alignment.CENTER,
                bgcolor=N.BLACK,
                expand=True,
            ))
            await asyncio.sleep(_duracion_splash())
        except Exception:
            pass
        finally:
            self.iniciar()

    # ---------- teclado ----------
    def _on_keyboard(self, e):
        if self._pantalla_licencia:
            return
        key = (getattr(e, "key", "") or "").lower()
        if key == "escape":
            try:
                dialogs = getattr(self.page, "_dialogs", None)
                if dialogs is not None and any(getattr(d, "open", False) for d in dialogs.controls):
                    self.page.pop_dialog()
                    self.page.update()
            except Exception:
                pass
            return
        try:
            self.sm._handle_keypress(e)
        except Exception:
            pass

    # ---------- permisos ----------
    def _puede(self, clave: str) -> bool:
        from utils.licencia import esta_activada_local
        if not esta_activada_local():
            return False
        from core.permisos import tiene

        return tiene(self.permisos, clave, self.es_admin)

    def _denegar(self):
        from ui.helpers import snack

        snack(self.page, "No tenés permiso para esta sección", ok=False)

    # ---------- navegación ----------
    async def _vigilar_licencia(self):
        from utils.licencia import esta_activada_local
        while True:
            await asyncio.sleep(30)
            dialogs = getattr(self.page, "_dialogs", None)
            busy = any(getattr(d,"open",False) for d in getattr(dialogs,"controls",[]))
            if not busy and not self._pantalla_licencia and not esta_activada_local():
                self.mostrar_activacion_licencia()

    def iniciar(self):
        from utils import licencia as _lic

        if not _lic.esta_activada_local():
            self.mostrar_activacion_licencia()
            return

        try:
            primer_uso = bool(self.db.es_primer_uso())
        except AttributeError:
            primer_uso = False
        if primer_uso:
            self.mostrar_primer_uso()
            return
        if not self.autenticado:
            if self.es_web and not self._restauracion_intentada:
                self._restauracion_intentada = True
                try:
                    self.page.run_task(self._restaurar_sesion)
                    return
                except Exception:
                    pass
            self.mostrar_login()
            return
        if self.modo_web == "stock":
            self.mostrar_ingreso_stock()
            return
        caja = self.db.obtener_caja_abierta()
        if caja:
            self.caja_actual = caja["id"]
            self.mostrar_ventana_principal()
        elif self._puede("CAJA"):
            self.mostrar_abrir_caja()
        else:
            self.caja_actual = 0
            self.mostrar_ventana_principal()

    def _set_vista(self, vista, *, licencia=False):
        self._pantalla_licencia = licencia
        self.vista_actual = vista
        self.page.controls.clear()
        self.page.add(vista)
        self.page.update()

    def mostrar_primer_uso(self):
        from componente_primer_uso import PrimerUsoView
        self._set_vista(PrimerUsoView(db_manager=self.db,
                                      on_finish=self.iniciar, page=self.page))

    def mostrar_activacion_licencia(self, mensaje=None):
        from componente_licencia import LicenciaView
        self._set_vista(LicenciaView(
            db_manager=self.db, page=self.page,
            on_activado=lambda: self.iniciar(), mensaje=mensaje, on_volver=self.iniciar), licencia=True)

    def mostrar_login(self):
        from componente_login import LoginView
        self._set_vista(LoginView(db_manager=self.db, on_login=self.on_login,
                                  page=self.page, on_licencia=self.mostrar_activacion_licencia))

    def _servicio_prefs(self):
        """Almacenamiento del navegador (localStorage) para recordar la sesión."""
        if self._prefs is None:
            self._prefs = ft.SharedPreferences()
            self.page.services.append(self._prefs)
        return self._prefs

    async def _restaurar_sesion(self):
        from utils import sesion_recordada as sr

        try:
            token = await self._servicio_prefs().get(sr.CLAVE_PREFS)
            usuario = sr.validar(token, self.db)
        except Exception:
            token, usuario = None, None
        if usuario:
            self._token_sesion = token
            self.on_login(usuario)
        else:
            self.iniciar()  # ya intentó restaurar: muestra el login

    async def _guardar_token(self, token: str):
        from utils import sesion_recordada as sr

        try:
            await self._servicio_prefs().set(sr.CLAVE_PREFS, token)
        except Exception:
            pass

    async def _borrar_token(self):
        from utils import sesion_recordada as sr

        try:
            await self._servicio_prefs().remove(sr.CLAVE_PREFS)
        except Exception:
            pass

    def on_login(self, usuario=None, recordar: bool = False):
        from core.permisos import permisos_todos

        if isinstance(usuario, dict):
            self.usuario = usuario
        else:
            self.usuario = {"usuario": "admin", "rol": "ADMIN",
                            "es_admin": True, "permisos": permisos_todos()}
        self.es_admin = bool(self.usuario.get("es_admin"))
        self.permisos = self.usuario.get("permisos") or {}
        try:
            self.db.set_usuario_actual(self.usuario.get("usuario") or "")
        except Exception:
            pass
        self.autenticado = True
        if recordar and self.es_web:
            from utils import sesion_recordada as sr

            self._token_sesion = sr.crear(self.usuario)
            try:
                self.page.run_task(self._guardar_token, self._token_sesion)
            except Exception:
                pass
        self.iniciar()

    def cerrar_sesion(self):
        if self._token_sesion:
            from utils import sesion_recordada as sr

            sr.revocar(self._token_sesion)
            self._token_sesion = None
            try:
                self.page.run_task(self._borrar_token)
            except Exception:
                pass
        self.autenticado = False
        self.caja_actual = None
        self.usuario = {}
        self.permisos = {}
        self.es_admin = False
        try:
            self.db.set_usuario_actual("")
        except Exception:
            pass
        self.mostrar_login()

    def mostrar_abrir_caja(self):
        if not self._puede("CAJA"):
            self._denegar()
            return
        from componente_abrir_caja import AbrirCajaView
        self._set_vista(AbrirCajaView(db_manager=self.db, on_caja_abierta=self.on_caja_abierta, page=self.page))

    def on_caja_abierta(self, caja_id):
        self.caja_actual = caja_id
        self.mostrar_ventana_principal()

    def mostrar_ventana_principal(self):
        from componente_ventana_principal import VentanaPrincipal
        self._set_vista(VentanaPrincipal(
            page=self.page, db_manager=self.db, caja_id=self.caja_actual,
            on_nueva_venta_teclado=lambda: self.mostrar_nueva_venta("descripcion"),
            on_nueva_venta_lector=lambda: self.mostrar_nueva_venta("codigo"),
            on_gestion_articulos=self.mostrar_gestion_articulos,
            on_cerrar_caja=self.mostrar_cerrar_caja,
            on_compras=self.mostrar_compras,
            on_historial_cajas=self.mostrar_historial_cajas,
            on_ingreso_stock=self.mostrar_ingreso_stock,
            on_salir=self.cerrar_sesion,
            permisos=self.permisos,
            es_admin=self.es_admin,
            on_roles_usuarios=self.mostrar_roles_usuarios,
            modo_cliente=False,
            on_licencia=self.mostrar_activacion_licencia,
        ))

    def mostrar_nueva_venta(self, filter_mode="descripcion"):
        if not self._puede("VENTAS"):
            self._denegar()
            return
        # Evitar apilar otra venta si ya hay un diálogo abierto.
        try:
            dialogs = getattr(self.page, "_dialogs", None)
            if dialogs is not None and any(
                    isinstance(d, ft.AlertDialog) and getattr(d, "open", False)
                    for d in dialogs.controls):
                return
        except Exception:
            pass
        from componente_nueva_venta import NuevaVentaView, SeleccionMetodoPagoView

        def cerrar_y_refrescar():
            # refrescar lista si la vista lo soporta, si no recargar
            try:
                if hasattr(self.vista_actual, "cargar_ventas"):
                    self.vista_actual.cargar_ventas()
                else:
                    self.mostrar_ventana_principal()
            except Exception:
                self.mostrar_ventana_principal()

        def abrir_venta(metodo_pago):
            modal = NuevaVentaView(
                db_manager=self.db, caja_id=self.caja_actual,
                on_confirmar=cerrar_y_refrescar, on_cerrar=cerrar_y_refrescar,
                filter_mode=filter_mode, page=self.page, sm_manager=self.sm,
                metodo_pago=metodo_pago)
            abrir_dialogo(self.page, modal)

        selector = SeleccionMetodoPagoView(
            db_manager=self.db, page=self.page, on_metodo=abrir_venta,
            sm_manager=self.sm)
        abrir_dialogo(self.page, selector)

    def mostrar_compras(self):
        if not self._puede("COMPRAS"):
            self._denegar()
            return
        from componente_compras import ComprasView
        self._set_vista(ComprasView(db_manager=self.db,
                                    on_volver=self.mostrar_ventana_principal,
                                    page=self.page))

    def mostrar_historial_cajas(self):
        if not self._puede("HISTORIAL_CAJAS"):
            self._denegar()
            return
        from componente_historial_cajas import HistorialCajasView
        self._set_vista(HistorialCajasView(db_manager=self.db,
                                           on_volver=self.mostrar_ventana_principal,
                                           page=self.page))

    def mostrar_ingreso_stock(self):
        if not self._puede("STOCK"):
            self._denegar()
            return
        from componente_ingreso_stock import IngresoStockView
        volver = (self.cerrar_sesion if self.modo_web == "stock"
                  else self.mostrar_ventana_principal)
        codigo, self.codigo_inicial = self.codigo_inicial, None
        self._set_vista(IngresoStockView(db_manager=self.db,
                                         on_volver=volver,
                                         page=self.page,
                                         codigo_inicial=codigo,
                                         mostrar_volver=self.modo_web != "stock"))

    def mostrar_roles_usuarios(self):
        if not self.es_admin:
            self._denegar()
            return
        from componente_roles import RolesUsuariosView
        self._set_vista(RolesUsuariosView(
            db_manager=self.db, on_volver=self.mostrar_ventana_principal,
            page=self.page, usuario_actual=self.usuario.get("usuario") or ""))

    def mostrar_gestion_articulos(self):
        if not self._puede("ARTICULOS"):
            self._denegar()
            return
        from componente_gestion_articulos import GestionArticulosView
        self._set_vista(GestionArticulosView(
            db_manager=self.db, on_volver=self.mostrar_ventana_principal,
            page=self.page, permisos=self.permisos, es_admin=self.es_admin))

    def mostrar_cerrar_caja(self):
        if not self._puede("CAJA"):
            self._denegar()
            return
        from componente_cerrar_caja import CerrarCajaModal

        def on_cerrada():
            self.caja_actual = None
            self.mostrar_abrir_caja()

        # CerrarCajaModal cierra solo; aquí primero cerramos el diálogo abierto
        modal = CerrarCajaModal(db_manager=self.db, caja_id=self.caja_actual,
                                on_caja_cerrada=on_cerrada, page=self.page)
        abrir_dialogo(self.page, modal)


def main(page: ft.Page):
    LibreriaApp(page)

if __name__ == "__main__":
    if any(arg in sys.argv for arg in ("--server","--web","--service","--install-service","--start-service","--stop-service","--uninstall-service")):
        raise SystemExit("Kiosmico independiente solo admite modo escritorio.")
    os.environ.pop("FLET_FORCE_WEB_SERVER", None)
    _SPLASH_CLOSE_FILE = _lanzar_splash()
    _preparar_icono_ventana()
    ft.run(main, view=ft.AppView.FLET_APP_HIDDEN if _SPLASH_CLOSE_FILE else ft.AppView.FLET_APP)
