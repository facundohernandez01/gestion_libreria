"""Login local con usuarios y roles.

Los usuarios se administran desde ROLES Y USUARIOS (solo ADMIN). Se mantiene
compatibilidad con el usuario/clave único de la tabla config.
"""
from __future__ import annotations

import json
from pathlib import Path

import flet as ft
from ui.paleta import N

from utils.paths import base_dir as _base_dir

_RECUERDO_LOGIN = _base_dir() / "login_recordado.json"


def _cargar_recordado() -> tuple[str, str]:
    """Nunca restaurar una contraseña desde un archivo local."""
    try:
        data = json.loads(_RECUERDO_LOGIN.read_text(encoding="utf-8"))
        usuario = str(data.get("usuario") or "")
        if "clave" in data:
            # Migración de instalaciones antiguas: quitar la clave en claro.
            _guardar_recordado(usuario, "")
        return usuario, ""
    except Exception:
        return "", ""


def _guardar_recordado(usuario: str, clave: str = "") -> None:
    """Solo se persiste el nombre de usuario; jamás la contraseña."""
    try:
        _RECUERDO_LOGIN.parent.mkdir(parents=True, exist_ok=True)
        _RECUERDO_LOGIN.write_text(
            json.dumps({"usuario": usuario}), encoding="utf-8")
        _RECUERDO_LOGIN.chmod(0o600)
    except Exception:
        pass


def _borrar_recordado() -> None:
    try:
        _RECUERDO_LOGIN.unlink()
    except Exception:
        pass

from ui.theme import (BTN_PRIMARIO, GRADIENTE_FONDO, GRADIENTE_NEON,
                      logo_widget, sombra_neon)

_USUARIO_DEFAULT = "admin"
_CLAVE_DEFAULT = "admin"
_NOMBRE_TIENDA_DEFAULT = "Tienda"


def nombre_tienda(db_manager) -> str:
    try:
        nombre = (db_manager.get_config_value("NOMBRE_NEGOCIO") or "").strip()
    except Exception:
        nombre = ""
    return nombre or _NOMBRE_TIENDA_DEFAULT


def credenciales_configuradas(db_manager) -> bool:
    try:
        if db_manager.listar_usuarios():
            return True
    except Exception:
        pass
    try:
        return bool(db_manager.get_config_value("LOGIN_USUARIO")
                    and db_manager.get_config_value("LOGIN_CLAVE"))
    except Exception:
        return False


def validar_login(db_manager, usuario: str, clave: str) -> bool:
    """No aceptar credenciales guardadas fuera de la tabla usuarios."""
    return db_manager.autenticar_usuario(usuario, clave) is not None


def LoginView(db_manager, on_login, page: ft.Page, on_licencia=None):
    from utils.licencia import demo_valido, dias_demo_restantes
    _rec_usuario, _rec_clave = _cargar_recordado()
    usuario_field = ft.TextField(
        label="Usuario", value=_rec_usuario, autofocus=True, width=320,
        prefix_icon=ft.Icons.PERSON_OUTLINE)
    clave_field = ft.TextField(
        label="Clave", password=True, can_reveal_password=True, width=320,
        value=_rec_clave,
        prefix_icon=ft.Icons.LOCK_OUTLINE)
    recordar_cb = ft.Checkbox(
        label="Recordar usuario", value=bool(_rec_usuario))
    error_text = ft.Text("", size=12, color=N.RED_400, visible=False)
    configurado = credenciales_configuradas(db_manager)
    ayuda = ft.Text(
        "No hay usuarios configurados. Completá el asistente de primer uso "
        "desde administración del POS."
        if not configurado else
        "Ingresá con el usuario y la clave asignados por el administrador.",
        size=11, italic=True, color=N.GREY_500,
        text_align=ft.TextAlign.CENTER)

    def ingresar(e=None):
        from core.db_factory import modo_actual
        error_conexion = None
        try:
            usuario = db_manager.autenticar_usuario(
                usuario_field.value, clave_field.value)
        except Exception as exc:
            usuario = None
            # No imprimir tokens, claves ni respuestas HTTP completas.
            error_conexion = str(exc) if isinstance(
                exc, (ConnectionError, RuntimeError)
            ) else "No se pudo iniciar sesión con POS Server. Verificá la conexión."
        if (usuario is None and error_conexion is None
                and modo_actual() != "cliente" and validar_login(
                    db_manager, usuario_field.value, clave_field.value)):
            from core.permisos import permisos_todos

            usuario = {
                "usuario": (usuario_field.value or "").strip(),
                "nombre": "Administrador", "rol": "ADMIN", "rol_id": 0,
                "es_admin": True, "activo": True,
                "permisos": permisos_todos(),
            }
        if usuario:
            # ApiClient ya obtuvo y almacenó la sesión POS en modo cliente.
            # Repetir el login generaba otro token y podía borrar la sesión
            # válida si esa segunda solicitud fallaba por timeout.
            if modo_actual() != "cliente":
                try:
                    import httpx
                    from adapters.entregas import set_session
                    from core.settings import settings
                    base = "http://127.0.0.1:" + str(settings.api_port)
                    response = httpx.post(base + "/pos/auth/login",
                        json={"usuario": usuario_field.value,
                              "clave": clave_field.value}, timeout=4)
                    if response.status_code == 200:
                        set_session(response.json()["access_token"])
                    else:
                        set_session(None)
                except Exception:
                    from adapters.entregas import set_session
                    set_session(None)
            if recordar_cb.value:
                _guardar_recordado(usuario_field.value or "")
            else:
                _borrar_recordado()
            try:
                on_login(usuario, bool(recordar_cb.value))
            except TypeError:
                on_login(usuario)
            return
        error_text.value = error_conexion or "Usuario o clave incorrectos"
        error_text.visible = True
        # Preservar el campo si el fallo es de conexión (no fue validado).
        if not error_conexion:
            clave_field.value = ""
        page.update()
        try:
            page.run_task(clave_field.focus)
        except Exception:
            pass

    usuario_field.on_submit = lambda _e: ingresar()
    clave_field.on_submit = ingresar

    def configurar_red(e=None):
        from database_manager import DatabaseManager
        from core.db_factory import modo_actual, _server_url
        from ui.helpers import abrir_dialogo, cerrar_dialogo
        db_local = DatabaseManager()
        modo = ft.Dropdown(label="Modo de conexión", value=modo_actual(), width=290,
            options=[ft.dropdown.Option("local", "Local"),
                     ft.dropdown.Option("servidor", "Servidor"),
                     ft.dropdown.Option("cliente", "Cliente LAN")])
        url = ft.TextField(label="URL del servidor POS", value=_server_url(), width=290)
        clave = ft.TextField(
            label="Clave LAN de POS Server (opcional si ya está configurada)",
            password=True, can_reveal_password=True, width=290,
            hint_text="Pegá la clave copiada desde POS Server",
        )
        estado = ft.Text("La clave se guarda en archivo privado de esta terminal (0600), nunca en la URL.", size=12, color=N.AMBER_400)
        candidatos = ft.Dropdown(label="Servidores encontrados (sin verificar)", width=290,
            visible=False, options=[])
        buscar = ft.TextButton("Buscar servidor", icon=ft.Icons.SEARCH)
        progreso = ft.ProgressRing(width=20, height=20, visible=False)

        def seleccionar_servidor(e):
            if candidatos.value:
                url.value = candidatos.value
                clave.value = ""
                estado.value = ("Servidor detectado, no autenticado. Confirmá su dirección "
                                "en POS Server antes de guardar o ingresar credenciales. "
                                "La búsqueda HTTP no establece una conexión segura.")
                page.update()

        candidatos.on_change = seleccionar_servidor

        async def buscar_servidores(e):
            import asyncio
            from server_manager import escanear_servidor
            from core.settings import settings
            buscar.disabled = True
            progreso.visible = True
            candidatos.visible = False
            candidatos.value = None
            candidatos.options = []
            estado.value = "Buscando servidores en tu red…"
            page.update()
            try:
                encontrados = await asyncio.to_thread(
                    escanear_servidor, puerto=settings.api_port)
                candidatos.options = [ft.dropdown.Option(x, x) for x in encontrados]
                candidatos.visible = bool(encontrados)
                estado.value = ("Seleccioná tu servidor y verificá su dirección antes de guardar."
                                if encontrados else
                                "No se encontraron servidores HTTP. Si usás conexión segura, "
                                "utilizá la dirección indicada por POS Server.")
            except Exception:
                estado.value = "No se pudo buscar el servidor. Revisá la conexión de red."
            finally:
                buscar.disabled = False
                progreso.visible = False
                page.update()

        buscar.on_click = buscar_servidores

        from services import client_tls
        kit_pendiente = None
        huella = ft.TextField(label="Huella SHA-256 de POS Server",
            hint_text="Copiala desde la consola del servidor", multiline=True,
            min_lines=2, max_lines=3, width=320, visible=False)
        importar = ft.TextButton("Importar kit de conexión", icon=ft.Icons.FOLDER_OPEN)

        async def importar_kit(e):
            nonlocal kit_pendiente
            try:
                from pathlib import Path
                archivos = await ft.FilePicker().pick_files(
                    allow_multiple=False, allowed_extensions=["zip"],
                    file_type=ft.FilePickerFileType.CUSTOM)
                if not archivos:
                    return
                if not archivos[0].path:
                    raise ValueError("El kit debe seleccionarse desde el POS de escritorio.")
                kit_pendiente = client_tls.leer_kit(Path(archivos[0].path))
                url.value = kit_pendiente[0]
                url.read_only = True
                buscar.disabled = True
                candidatos.visible = False
                modo.value = "cliente"
                clave.value = ""
                huella.value = ""
                huella.visible = True
                estado.value = ("Kit leído. Confirmá su huella con la que muestra POS Server. "
                                "No es necesario instalar certificados en el sistema.")
            except Exception:
                estado.value = "No se pudo leer el kit. Elegí un ZIP de conexión POS válido."
            page.update()

        importar.on_click = importar_kit

        codigo_pos = ft.TextField(label="Código de vinculación de caja",
            hint_text="XXXX-XXXX-XXXX-XXXX", password=True, can_reveal_password=True, width=320)
        guardar_btn = ft.FilledButton("Guardar conexión")
        cancelar_btn = ft.TextButton("Cancelar", on_click=lambda e: cerrar_dialogo(page))

        async def guardar(e):
            import asyncio
            guardar_btn.disabled = True
            cancelar_btn.disabled = True
            importar.disabled = True
            buscar.disabled = True
            progreso.visible = True
            page.update()
            try:
                address = (url.value or "").strip()
                code = (codigo_pos.value or "").strip()
                if kit_pendiente is not None:
                    if modo.value != "cliente" or address != kit_pendiente[0]:
                        raise ValueError("La dirección debe coincidir con el kit POS.")
                    if not code:
                        raise ValueError("Ingresá el código de vinculación generado en POS Server.")
                    from core.terminal_identity import terminal_id
                    await asyncio.to_thread(client_tls.vincular_con_kit,
                        address, kit_pendiente[1], huella.value or "", code, terminal_id())
                elif code:
                    if modo.value != "cliente":
                        raise ValueError("El código corresponde a una caja cliente.")
                    from core.terminal_identity import terminal_id
                    await asyncio.to_thread(client_tls.vincular_con_perfil, address, code, terminal_id())
                elif modo.value == "cliente":
                    client_tls.opciones_http(address)
                    if (clave.value or "").strip():
                        from core.settings import guardar_clave_lan_local, credencial_pos_local
                        if credencial_pos_local():
                            raise ValueError("Esta caja ya tiene identidad individual. Usá un código nuevo para vincularla.")
                        guardar_clave_lan_local(clave.value)
                db_local.set_config("MODO_RED", modo.value)
                db_local.set_config("SERVER_URL", (url.value or "").strip())
            except (ValueError, OSError) as exc:
                estado.value = str(exc)
                return
            finally:
                guardar_btn.disabled = False
                cancelar_btn.disabled = False
                importar.disabled = False
                buscar.disabled = kit_pendiente is not None
                progreso.visible = False
                page.update()
            codigo_pos.value = ""
            clave.value = ""
            cerrar_dialogo(page)
            estado.value = "Configuración guardada. Reiniciá el POS."
            page.update()
        guardar_btn.on_click = guardar
        dlg = ft.AlertDialog(modal=True, title=ft.Text("Conexión de esta terminal"),
            content=ft.Column([modo, importar, huella, ft.Row([buscar, progreso]), candidatos, url, codigo_pos, clave, estado], tight=True, spacing=12, scroll=ft.ScrollMode.AUTO),
            actions=[cancelar_btn, guardar_btn])
        abrir_dialogo(page, dlg)

    tarjeta = ft.Container(
        content=ft.Column([
            ft.Icon(ft.Icons.LOCK_PERSON, size=56, color=N.BLUE_300),
            ft.Text("INICIAR SESIÓN", size=22, weight=ft.FontWeight.BOLD),
            ft.Text("Sistema de Gestión", size=12, color=N.GREY_400),
            ft.Container(height=8),
            usuario_field,
            clave_field,
            recordar_cb,
            error_text,
            ft.FilledButton(
                "INGRESAR", icon=ft.Icons.LOGIN, width=320, height=46,
                style=BTN_PRIMARIO, on_click=ingresar),
            ayuda,
            ft.TextButton(f"Demo · {dias_demo_restantes()} días restantes · Activar licencia", visible=demo_valido() and on_licencia is not None, on_click=lambda e: on_licencia() if on_licencia else None),
            ft.TextButton("Conectar con mi comercio", icon=ft.Icons.SETTINGS_ETHERNET, on_click=configurar_red),
        ], horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=10),
        padding=32, border_radius=14, width=400,
        bgcolor=ft.Colors.with_opacity(0.55, N.DEEP),
        border=ft.Border.all(1.5, ft.Colors.with_opacity(0.7, N.CYAN)),
        shadow=sombra_neon(N.VIOLET, 40, 0.35),
    )

    return ft.Container(
        content=ft.Column([
            ft.Container(
                content=ft.Column([
                    logo_widget(48),
                    ft.Text(nombre_tienda(db_manager), size=26,
                            weight=ft.FontWeight.BOLD, color=ft.Colors.WHITE,
                            text_align=ft.TextAlign.CENTER),
                ], horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=4),
                gradient=GRADIENTE_NEON, shadow=sombra_neon(N.CYAN, 30, 0.4),
                padding=16, border_radius=12,
                width=400, alignment=ft.Alignment.CENTER),
            ft.Container(height=16),
            tarjeta,
        ], horizontal_alignment=ft.CrossAxisAlignment.CENTER,
           alignment=ft.MainAxisAlignment.CENTER, spacing=0, expand=True),
        padding=20, expand=True, alignment=ft.Alignment.CENTER,
        gradient=GRADIENTE_FONDO,
    )
