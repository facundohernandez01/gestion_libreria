"""Activation, trial and checkout screen for the desktop edition."""
from __future__ import annotations
import asyncio
import flet as ft
from ui.paleta import N
from utils import licencia as lic


def LicenciaView(db_manager=None, page=None, on_activado=None, mensaje=None, on_volver=None):
    estado = lic.estado_demo()
    activa = estado == "activa"
    vencida = estado == "vencida"
    disponible = lic.demo_disponible()
    titulo = "Tu demo de 30 días venció" if vencida else ("Activá tu licencia" if activa else "Bienvenido a Kiosmico")
    descripcion = ("El período de prueba terminó. Comprá tu licencia o ingresá la que ya recibiste. Tus ventas, stock y configuración se conservan."
                   if vencida else f"Te quedan {lic.dias_demo_restantes()} días de prueba. Activá tu licencia cuando quieras."
                   if activa else "Si ya compraste Kiosmico, ingresá tu licencia. También podés probarlo durante 30 días."
                   if disponible else "Ingresá tu licencia para continuar. La prueba ya no está disponible en este equipo.")
    clave = ft.TextField(label="Clave de licencia", width=340, autofocus=True, password=True, can_reveal_password=True)
    status = ft.Text(mensaje or "", visible=bool(mensaje), color=N.RED_400)
    progress = ft.ProgressRing(width=22, height=22, visible=False)
    activar_btn = ft.FilledButton("Activar licencia", icon=ft.Icons.CHECK)
    demo_btn = ft.OutlinedButton("Probar gratis 30 días", visible=disponible)
    comprar = ft.FilledButton("Comprar licencia", url=lic.COMPRA_URL, visible=vencida)
    comprar_alt = ft.OutlinedButton("Comprar licencia", url=lic.COMPRA_URL, visible=not vencida)
    volver = ft.TextButton("Continuar con la demo", visible=activa and on_volver is not None,
                           on_click=lambda e: on_volver() if on_volver else None)
    busy = False

    async def ejecutar(e, demo=False):
        nonlocal busy
        if busy:
            return
        key = (clave.value or "").strip()
        if not demo and not key:
            status.value = "Ingresá la clave que recibiste al comprar."
            status.visible = True
            page.update()
            return
        busy = True
        activar_btn.disabled = demo_btn.disabled = volver.disabled = clave.disabled = True
        progress.visible = True
        status.visible = True
        status.color = N.GREY_400
        status.value = "Activando demo…" if demo else "Validando y registrando este equipo…"
        page.update()
        try:
            result = await asyncio.to_thread(lic.activar_demo if demo else lic.activar_licencia, *(() if demo else (key,)))
            ok, message = result[:2]
            if ok and not lic.esta_activada_local():
                ok, message = False, "No se pudo guardar la activación local."
        except (OSError, ValueError):
            ok, message = False, "No se pudo guardar la licencia. Revisá los permisos de la carpeta de datos y reintentá."
        finally:
            busy = False
            activar_btn.disabled = demo_btn.disabled = volver.disabled = clave.disabled = False
            progress.visible = False
        status.color = N.GREEN_400 if ok else N.RED_400
        status.value = message
        page.update()
        if ok and on_activado:
            clave.value = ""
            on_activado()

    async def iniciar_demo(e):
        await ejecutar(e, demo=True)

    activar_btn.on_click = ejecutar
    clave.on_submit = ejecutar
    demo_btn.on_click = iniciar_demo
    tarjeta = ft.Container(content=ft.Column([
        ft.Icon(ft.Icons.LOCK, size=48, color=N.BLUE_300),
        ft.Text(titulo, size=21, weight=ft.FontWeight.BOLD, text_align=ft.TextAlign.CENTER),
        ft.Text(descripcion, size=13, color=N.GREY_400, text_align=ft.TextAlign.CENTER),
        comprar, clave, activar_btn, comprar_alt, demo_btn, volver, progress, status
    ], horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=12, scroll=ft.ScrollMode.AUTO),
        padding=24, border_radius=14, width=450, bgcolor=ft.Colors.with_opacity(.55,N.DEEP))
    return ft.Container(content=ft.Column([tarjeta], alignment=ft.MainAxisAlignment.CENTER,
        horizontal_alignment=ft.CrossAxisAlignment.CENTER, expand=True, scroll=ft.ScrollMode.AUTO),
        expand=True, padding=16, alignment=ft.Alignment.CENTER)
